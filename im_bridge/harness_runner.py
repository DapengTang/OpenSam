"""Read the Harness NDJSON stream without forwarding private events."""

import json
import os
import re
import selectors
import signal
import subprocess
import time

from .agent_base import AgentResult
from .deepseek_credentials import LoopError
from .progress import emit

IDLE_SECONDS = 300
MAX_LINE = 4 * 1024 * 1024
SESSION = re.compile(r"[a-zA-Z0-9_-]{1,128}")
ERRORS = {
    "auth": "账号认证失败，请检查 Harness 登录或凭据。",
    "model": "模型不可用或无权使用，请核对模型及账号权限。",
    "quota": "额度不足或请求受限，请核对余额和请求频率。",
    "profile": "无法加载 profile 或启动配置，请检查本机组件设置。",
    "network": "连接模型服务失败，请检查网络及服务可用性。",
    "permission": "操作被权限策略拒绝，未自动提升权限。",
    "session": "无法核对原生会话，已停止续接。",
    "protocol": "客户端返回的事件格式不完整或不正确。",
    "exit": "客户端异常退出，未收到可信的完成结果。",
    "incomplete": "客户端未确认任务完成，请核对执行记录。",
    "launch": "无法启动客户端，请检查程序路径、执行权限和工作区。",
    "idle": "等待执行进度超时，已停止本次客户端。请核对实际结果，勿重复提交。",
    "io": "客户端通信中断，请核对执行记录。",
}


class HarnessError(LoopError):
    def __init__(self, code):
        self.code = code
        super().__init__("DeepSeek Harness " + ERRORS[code])


def error_kind(diagnostic, fallback):
    for pattern, code in (
        (r"unknown session|session.*(?:not found|locked|busy)|session_not_found", "session"),
        (
            r"\b401\b|unauthori[sz]ed|authentication|not logged in|invalid.api.key|login required|未登录|认证失败",
            "auth",
        ),
        (r"\b(?:402|429)\b|quota|rate.limit|insufficient.balance|余额不足|限流", "quota"),
        (r"\b403\b|model|模型", "model"),
        (r"profile|patch list|unknown option|invalid config", "profile"),
        (r"permission|approval|sandbox|权限不足", "permission"),
        (r"network|timeout|timed out|econn|enotfound|fetch failed|socket|网络", "network"),
    ):
        if re.search(pattern, diagnostic, re.IGNORECASE):
            return code
    return fallback


def _stop(proc):
    # The launcher can have children still holding stdout after it exits.
    try:
        os.killpg(proc.pid, signal.SIGTERM)
        try:
            proc.wait(timeout=2)
        except subprocess.TimeoutExpired:
            pass
        os.killpg(proc.pid, signal.SIGKILL)
    except ProcessLookupError:
        pass
    proc.wait()


def _stream(proc, prompt, expected, on_session, idle, total=None):
    remaining = memoryview(prompt.encode())
    buffer = bytearray()
    stderr = bytearray()
    sid, final, failure = "", None, ""
    hard_stop = time.monotonic() + total if total is not None else float("inf")
    deadline = min(time.monotonic() + idle, hard_stop)
    last_step = 0
    with selectors.DefaultSelector() as poll:
        poll.register(proc.stdout, selectors.EVENT_READ)
        poll.register(proc.stderr, selectors.EVENT_READ)
        poll.register(proc.stdin, selectors.EVENT_WRITE)
        os.set_blocking(proc.stdin.fileno(), False)
        while poll.get_map():
            wait = deadline - time.monotonic()
            if wait <= 0:
                raise HarnessError("idle")
            for key, _ in poll.select(wait):
                stream = key.fileobj
                if stream is proc.stdin:
                    try:
                        remaining = remaining[os.write(key.fd, remaining[:8192]) :]
                    except BlockingIOError:
                        continue
                    except BrokenPipeError:
                        remaining = b""
                    if not remaining:
                        poll.unregister(stream)
                        stream.close()
                    continue
                chunk = os.read(key.fd, 65536)
                if not chunk:
                    poll.unregister(stream)
                if stream is proc.stderr:
                    stderr.extend(chunk)
                    del stderr[:-8192]
                    continue
                buffer.extend(chunk or b"\n")
                lines = buffer.split(b"\n")
                buffer = lines.pop()
                if len(buffer) > MAX_LINE:
                    raise HarnessError("protocol")
                for line in lines:
                    if not line.strip():
                        continue
                    try:
                        event = json.loads(line)
                    except (ValueError, RecursionError):
                        raise HarnessError("protocol") from None
                    if not isinstance(event, dict) or not isinstance(event.get("type"), str) or final:
                        raise HarnessError("protocol")
                    kind = event["type"]
                    if kind in ("session", "final"):
                        observed = event.get("sessionId")
                        if (
                            not isinstance(observed, str)
                            or not SESSION.fullmatch(observed)
                            or (expected and expected != observed)
                            or (sid and sid != observed)
                        ):
                            raise HarnessError("session")
                        if not sid:
                            sid = observed
                            if on_session:
                                on_session(sid)
                    if kind == "status":
                        step = event.get("step")
                        if type(step) is int and last_step < step < 1000000:
                            last_step = step
                            emit("harness", "status", "DeepSeek Harness", f"正在执行第 {step} 步", "running")
                    elif kind == "error":
                        failure = str(event)[:4096]
                    elif kind == "final":
                        final = event
                    if kind in (
                        "session",
                        "status",
                        "thinking",
                        "text",
                        "tool",
                        "tool_call",
                        "tool_result",
                        "final",
                    ):
                        deadline = min(time.monotonic() + idle,hard_stop)
    try:
        code = proc.wait(timeout=max(0, deadline - time.monotonic()))
    except subprocess.TimeoutExpired:
        raise HarnessError("idle") from None
    reason = final.get("reason") if final else None
    if code or failure or not final or not isinstance(reason, dict) or reason.get("kind") != "completed":
        diagnostic = failure + " " + str(reason)[:4096] + " " + stderr.decode(errors="ignore")
        raise HarnessError(error_kind(diagnostic, "exit" if code else "incomplete"))
    if not isinstance(final.get("text"), str) or not final["text"].strip():
        raise HarnessError("incomplete")
    return AgentResult(True, text=final["text"], native_session_id=sid, task_completed=True)


def run(args, root, env, prompt, expected="", *, on_session=None, write=False, idle=None, total=None):
    if expected and not SESSION.fullmatch(expected):
        raise HarnessError("session")
    emit("harness", "status", "DeepSeek Harness", "本轮允许工作区写入" if write else "本轮只读", "running")
    try:
        proc = subprocess.Popen(
            args,
            cwd=root,
            env=env,
            start_new_session=True,
            stdin=subprocess.PIPE,
            stdout=subprocess.PIPE,
            stderr=subprocess.PIPE,
        )
    except OSError:
        raise HarnessError("launch") from None
    with proc:
        try:
            result = _stream(proc, prompt, expected, on_session, idle or IDLE_SECONDS, total)
        except BaseException as exc:
            _stop(proc)
            if isinstance(exc, OSError):
                raise HarnessError("io") from None
            raise
    emit("harness", "status", "DeepSeek Harness", "已收到客户端最终答复")
    return result
