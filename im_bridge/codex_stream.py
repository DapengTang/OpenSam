"""Bounded, timeout-aware JSONL consumption for codex exec."""
import json
import logging
import os
import re
import signal
import selectors
import subprocess
import time
import threading
from dataclasses import dataclass
from typing import Callable

from . import usage_meter
from .channel_status import process_started
from .progress import codex_event, emit


MODEL_UNAVAILABLE_NOTICE = "当前 Codex 模型不可用，或当前账户没有该模型的使用权限。请选择可用模型后重试。"


def _model_unavailable(error):
    if isinstance(error, dict):
        if error.get("code") == "model_not_found":
            return True
        error = error.get("message")
    return isinstance(error, str) and (
        re.search(r'"code"\s*:\s*"model_not_found"', error) is not None
        or "not supported when using Codex with a ChatGPT account" in error
    )


class CodexStopped(RuntimeError):
    """Managed shutdown interrupted an invocation without a protocol terminal."""


class CodexControl:
    """Stop only Popen objects created by this process and registered here.

    Database PIDs are observation evidence, never a signal target. Controls stay
    reachable during terminal-process reaping so shutdown need not wait its grace.
    """
    def __init__(self):
        self._pid = os.getpid()
        self._stopped = threading.Event()
        self._lock = threading.Lock()
        self._children = set()

    @property
    def stopped(self):
        return self._stopped.is_set()

    def register(self, process):
        if os.getpid() != self._pid:
            raise CodexStopped("Codex process control cannot cross a process boundary")
        with self._lock:
            self._children.add(process)
        if self.stopped:
            self._signal(process, kill=False)

    def unregister(self, process):
        with self._lock:
            self._children.discard(process)

    def _owned(self):
        if os.getpid() != self._pid:
            return ()
        with self._lock:
            return tuple(self._children)

    @staticmethod
    def _signal(process, *, kill):
        try:
            group = getattr(process, "_sam_owned_group", None)
            if group is not None:
                os.killpg(group, signal.SIGKILL if kill else signal.SIGTERM)
            elif process.poll() is None:
                process.kill() if kill else process.terminate()
        except (ProcessLookupError, OSError):
            pass

    def request_stop(self):
        self._stopped.set()
        for process in self._owned():
            self._signal(process, kill=False)

    def has_live_children(self):
        return any(process.poll() is None or _owned_group_alive(process) for process in self._owned())

    def stop(self, timeout=3):
        """Bounded termination, with kill only for this control's own children."""
        self.request_stop()
        deadline = time.monotonic() + max(0, timeout)
        graceful_until = min(deadline, time.monotonic() + .5)
        while self.has_live_children() and time.monotonic() < graceful_until:
            time.sleep(.025)
        for process in self._owned():
            self._signal(process, kill=True)
        while self.has_live_children() and time.monotonic() < deadline:
            time.sleep(.025)
        return not self.has_live_children()


@dataclass(frozen=True)
class CodexObserver:
    """Durable execution observations; callback failures abort this invocation."""
    on_spawn: Callable[[int, str], None]
    on_thread: Callable[[str], None]
    control: CodexControl | None = None


class CodexProtocolError(RuntimeError):
    """Safe protocol/identity failure without raw subprocess diagnostics."""


@dataclass
class CodexReplyProgress:
    """Track the first useful output of a read-only local reply."""
    first_output_timeout: float | None = None
    turn_started: bool = False
    received_output: bool = False
    cleanup_confirmed: bool = False

    def observe(self, event):
        event_type = event.get("type")
        if event_type == "turn.started" and not self.turn_started:
            self.turn_started = True
            if not self.received_output:
                emit("codex", "status", "等待模型答复", "", "running")
        if self.received_output or event_type not in {"item.started", "item.updated", "item.completed"}:
            return
        item = event.get("item")
        if not isinstance(item, dict) or item.get("type") not in {
            "agent_message", "reasoning", "command_execution", "mcp_tool_call",
            "web_search", "todo_list", "file_change",
        }:
            return
        self.received_output = True
        emit("codex", "status", "已收到 Codex 处理进度", "", "running")

    @property
    def timeout_message(self):
        if self.received_output:
            return "Codex 处理超时。"
        return "等待模型答复超时。" if self.turn_started else "Codex 启动超时。"


def _owned_group_alive(process):
    group = getattr(process, "_sam_owned_group", None)
    if group is None:
        return False
    try:
        os.killpg(group, 0)
        return True
    except ProcessLookupError:
        return False
    except PermissionError:
        return True  # Inability to inspect is not proof of completed cleanup.


def _close_process(process, control=None):
    """Bounded cleanup; only the child owned by this invocation is signalled."""
    try:
        if process.poll() is None:
            CodexControl._signal(process, kill=False)
            try:
                process.wait(timeout=2)
            except subprocess.TimeoutExpired:
                CodexControl._signal(process, kill=True)
                try:
                    process.wait(timeout=2)
                except subprocess.TimeoutExpired:
                    logging.getLogger(__name__).warning("Codex owned child cleanup remains unconfirmed")
        if _owned_group_alive(process):
            # The dedicated group contains only descendants of this invocation;
            # a leader exiting first must not leave a command running unnoticed.
            CodexControl._signal(process, kill=True)
    finally:
        process.stdout.close()
        process.stderr.close()
        if control is not None and process.poll() is not None and not _owned_group_alive(process):
            control.unregister(process)


def _reap_completed_process(process, control=None):
    """Drain without retaining diagnostics; allow a short natural shutdown grace."""
    try:
        deadline = time.monotonic() + 5
        with selectors.DefaultSelector() as selector:
            selector.register(process.stdout, selectors.EVENT_READ)
            selector.register(process.stderr, selectors.EVENT_READ)
            while selector.get_map() and time.monotonic() < deadline and not (control and control.stopped):
                for key, _ in selector.select(.25):
                    if not os.read(key.fileobj.fileno(), 65536):
                        selector.unregister(key.fileobj)
            if process.poll() is None and time.monotonic() < deadline and not (control and control.stopped):
                try:
                    process.wait(timeout=max(.01, deadline - time.monotonic()))
                except subprocess.TimeoutExpired:
                    pass
    except Exception:
        logging.getLogger(__name__).warning("Codex shutdown drain failed")
    finally:
        _close_process(process, control)


def run_codex(cmd, *, cwd, env, timeout, observer: CodexObserver | None = None,
              reply_progress: CodexReplyProgress | None = None, stdin=subprocess.DEVNULL):
    """Return a CompletedProcess compatible result containing only public reply events."""
    control = observer.control if observer is not None else None
    if control is not None and control.stopped:
        raise CodexStopped("Codex startup stopped before process creation")
    own_group = control is not None or reply_progress is not None
    finish_usage = usage_meter.begin("codex")
    process = subprocess.Popen(cmd, cwd=cwd, env=env, stdin=stdin,
                               stdout=subprocess.PIPE, stderr=subprocess.PIPE,
                               start_new_session=own_group)
    if own_group:
        process._sam_owned_group = process.pid
    start = time.monotonic()
    deadline = start + timeout
    first_deadline = deadline
    if reply_progress is not None and reply_progress.first_output_timeout is not None:
        first_deadline = min(deadline, start + reply_progress.first_output_timeout)
    buffers = {"stdout": b"", "stderr": b""}
    dropping = {"stdout": False, "stderr": False}
    replies, thread_id, turn_failed = {}, "", False
    turn_completed, cleanup_delegated = False, False
    failure_notice = ""
    started = ""
    max_line = 2 * 1024 * 1024

    def time_left():
        limit = first_deadline if reply_progress is not None and not reply_progress.received_output else deadline
        remaining = limit - time.monotonic()
        if remaining <= 0:
            raise subprocess.TimeoutExpired(cmd, limit - start)
        return remaining

    def consume(raw):
        nonlocal thread_id, turn_failed, turn_completed, failure_notice
        if turn_completed or turn_failed:
            return
        try:
            event = json.loads(raw)
        except (ValueError, UnicodeDecodeError):
            return
        if not isinstance(event, dict):
            return
        if event.get("type") == "thread.started":
            sid = event.get("thread_id")
            if observer is not None and (not isinstance(sid, str) or not re.fullmatch(r"[A-Za-z0-9][A-Za-z0-9_-]{0,255}", sid)
                                         or (thread_id and thread_id != sid)):
                raise CodexProtocolError("Codex returned an inconsistent thread identity")
            if isinstance(sid, str):
                if observer is not None and sid != thread_id:
                    observer.on_thread(sid)
                thread_id = sid
        if event.get("type") in {"error", "turn.failed"}:
            # The CLI may wrap an HTTP error in its message. Only carry a known fixed notice.
            if _model_unavailable(event.get("error") or event):
                failure_notice = MODEL_UNAVAILABLE_NOTICE
        if event.get("type") == "turn.failed":
            turn_failed = True
        if event.get("type") == "turn.completed":
            turn_completed = True
        if finish_usage and (turn_completed or turn_failed):
            finish_usage(event.get("usage"))
        if reply_progress is not None:
            reply_progress.observe(event)
        codex_event(event)
        item = event.get("item", {})
        if event.get("type") == "item.completed" and isinstance(item, dict) and item.get("type") == "agent_message":
            text = item.get("text")
            if isinstance(text, str):
                # Keep the final message; public commentary is already in the progress history.
                replies.clear()
                replies["last"] = text

    try:
        if control is not None:
            control.register(process)
        if observer is not None:
            started = process_started(process.pid)
            observer.on_spawn(process.pid, started)
        with selectors.DefaultSelector() as selector:
            selector.register(process.stdout, selectors.EVENT_READ, "stdout")
            selector.register(process.stderr, selectors.EVENT_READ, "stderr")
            while selector.get_map() and not (turn_completed or turn_failed):
                for key, _ in selector.select(min(time_left(), .25)):
                    name = key.data
                    data = os.read(key.fileobj.fileno(), 65536)
                    if not data:
                        if name == "stdout" and buffers[name] and not dropping[name]: consume(buffers[name])
                        selector.unregister(key.fileobj)
                        continue
                    # Drain stderr without persisting raw diagnostics or credentials.
                    if name == "stderr": continue
                    for index, chunk in enumerate(data.split(b"\n")):
                        if index:
                            if not dropping[name]: consume(buffers[name])
                            buffers[name], dropping[name] = b"", False
                        if not dropping[name]:
                            buffers[name] += chunk
                            if len(buffers[name]) > max_line:
                                buffers[name], dropping[name] = b"", True
                                emit("oversize", "notice", "部分步骤内容过长", "单条事件超过 2 MiB，已跳过。")
                # Consume already-arrived frames first. A real terminal remains
                # authoritative even when shutdown is requested concurrently.
                if control is not None and control.stopped and not (turn_completed or turn_failed):
                    raise CodexStopped("Codex stopped without a protocol terminal")
            if turn_completed or turn_failed:
                # A terminal protocol event closes the turn. CLI shutdown is not
                # part of answer latency, and its exit code is no longer the result.
                code = int(turn_failed)
            else:
                code = process.wait(timeout=time_left()) or 1
        if turn_completed or turn_failed:
            reaper = threading.Thread(target=_reap_completed_process, args=(process, control),
                                      name="codex-shutdown", daemon=False)
            reaper.start()
            cleanup_delegated = True
        output = json.dumps({"type": "thread.started", "thread_id": thread_id}) + "\n"
        if replies:
            output += json.dumps({"type": "item.completed", "item": {"type": "agent_message", "text": replies["last"]}})
        diagnostic = failure_notice or "Codex 执行失败，请检查本机后端连接或稍后重试。"
        result = subprocess.CompletedProcess(cmd, code or int(turn_failed), output, diagnostic if code or turn_failed else "")
        # A process exit is never a substitute for the JSONL protocol terminal.
        # These fields are observations, not text inferred from the final answer.
        result.protocol_terminal = "failed" if turn_failed else "completed" if turn_completed else ""
        result.process_pid, result.process_started = process.pid, started
        result.native_session_id = thread_id
        return result
    finally:
        if not cleanup_delegated:
            _close_process(process, control)
            if reply_progress is not None:
                reply_progress.cleanup_confirmed = process.poll() is not None and not _owned_group_alive(process)
