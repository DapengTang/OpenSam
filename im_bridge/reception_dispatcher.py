"""Bounded per-conversation FIFO admission, independent of engineering workers.

Only accepted turns are durable. Cancellation of a waiting callback during
shutdown does not invent an accepted receipt. The cross-process conversation
lock remains held by process_reception until its running model call ends.
"""
from collections import deque
from concurrent.futures import Future, ThreadPoolExecutor, wait
import threading
import logging
import hashlib
import time
from dataclasses import replace


class ReceptionBusy(RuntimeError):
    pass


class ReceptionDispatcher:
    def __init__(self, *, workers=4, capacity=64):
        self._pool = ThreadPoolExecutor(max_workers=workers, thread_name_prefix="reception")
        self._lock = threading.RLock()
        self._queues = {}
        self._futures = set()
        self._capacity = capacity
        self._closed = False

    def submit(self, key, callback):
        with self._lock:
            if self._closed or len(self._futures) >= self._capacity:
                raise ReceptionBusy("接待队列繁忙或正在停止，请稍后重试。")
            future = Future()
            self._futures.add(future)
            queue = self._queues.setdefault(key, deque())
            queue.append((future, callback))
            if len(queue) == 1:
                self._pool.submit(self._run, key)
            return future

    def submit_if_idle(self, key, callback):
        """Schedule a persisted conversation only if it has no local callback."""
        with self._lock:
            if self._queues.get(key):
                return None
            return self.submit(key, callback)

    def _run(self, key):
        with self._lock:
            queue = self._queues.get(key)
            if not queue:
                return
            future, callback = queue[0]
            run = future.set_running_or_notify_cancel()
        try:
            if run:
                try:
                    future.set_result(callback())
                except BaseException as error:
                    future.set_exception(error)
        finally:
            with self._lock:
                self._futures.discard(future)
                queue.popleft()
                if queue:
                    if self._closed:
                        for waiting, _ in queue:
                            waiting.cancel()
                            self._futures.discard(waiting)
                        del self._queues[key]
                    else:
                        self._pool.submit(self._run, key)
                else:
                    del self._queues[key]

    def close_admission(self):
        with self._lock:
            self._closed = True

    def stop(self, timeout=60):
        self.close_admission()
        with self._lock:
            # Never cancel a running future or release its conversation lock.
            for future in tuple(self._futures):
                future.cancel()
            pending = tuple(f for f in self._futures if f.running())
        if pending:
            _, unfinished = wait(pending, timeout=timeout)
        else:
            unfinished = ()
        # A blocked callback remains owned by the process. Callers must not
        # close its registry underneath it when the grace period is exceeded.
        self._pool.shutdown(wait=False)
        return not unfinished


def dispatch_reply(router, message, deliver, *, on_accepted=None):
    """Keep transport readers free while one conversation awaits its answer."""
    runtime = vars(router).get("reply_runtime")
    if runtime is not None:
        message = replace(message, durable_reply=True)
    def process():
        reply = router.process(message, on_accepted=on_accepted) if on_accepted else router.process(message)
        if getattr(reply, "status", "") == "silent":
            return
        if runtime is not None and runtime.owns(message):
            runtime.wake()
            return "queued_for_delivery"
        # A model may have been running while the operator revoked admission.
        # Keep its local result, but never send it after that revocation.
        if not isinstance(getattr(router, "dispatcher", None), ReceptionDispatcher) or message_allowed(router, message):
            from . import group_context
            if (message.platform in {"feishu","dingtalk"} and not message.is_direct
                    and not message.bot_instance.startswith("dws-personal:") and isinstance(reply.text, str)):
                reply.text = group_context.mask(reply.text)
            if not group_context.still_allowed(router, message, reply):
                return
            if isinstance(getattr(reply, "group_guard", None), tuple):
                reply.before_send = lambda: group_context.still_allowed(router, message, reply)
            accepted = deliver(reply)
            if accepted is not False and group_context.still_allowed(router, message, reply):
                group_context.published(getattr(router,"desktop_store",None), message, reply)
    dispatcher = getattr(router, "dispatcher", None)
    if (isinstance(dispatcher,ReceptionDispatcher) and message.platform=="feishu" and message.is_direct
            and router.config.agent.topic_routing and router.config.agent.loop_enabled and message.platform_msg_id):
        return dispatcher.submit((message.chat_id,message.platform_msg_id),process)
    if router.config.agent.type.lower() != "deepagents" or not isinstance(dispatcher, ReceptionDispatcher):
        return process()
    message = admit_message(router, message, on_accepted=on_accepted)
    if message is None:
        return None
    on_accepted = None  # Admission has already acknowledged this immutable turn.
    key = router.desktop_store.conversation_id(message)
    future = dispatcher.submit(key, process)
    def report(done):
        if not done.cancelled() and done.exception() is not None:
            logging.getLogger(__name__).warning("Reception/delivery callback failed; diagnostics omitted")
    future.add_done_callback(report)
    return future


def admit_message(router, message, *, on_accepted=None):
    """Persist a trusted IM message before enqueuing model work or transport ACK.

    Media is downloaded into the controlled attachment store first; signed URLs
    and download tokens remain ephemeral. Restart may reconstruct the turn solely
    from persisted parts, including a static failed-media receipt.
    """
    from .reception_store import ReceptionStore, ReceptionStoreError
    if not message_allowed(router, message):
        return None
    store = ReceptionStore(router.config, router.attachment_store)
    prepared = store.prepare(message)
    # Serialize download/accept for the same immutable platform message without
    # taking the conversation's long model/checkpoint lock.
    from .reception_checkpoint import ReceptionCheckpointStore
    admission = ReceptionCheckpointStore(store.path.with_name("reception-admission.sqlite3"))
    with admission.lock(hashlib.sha256(prepared["source_message_key"].encode()).hexdigest(), blocking=True):
        prior = store.for_message(prepared["conversation_id"], prepared["source_message_key"])
        if prior and message.attachment_loader:
            original = store.message(prior["turn_id"])
            if any(original.get(name) != getattr(message, name) for name in
                   ("text", "sender_id", "platform", "bot_instance", "chat_id")):
                raise ReceptionStoreError("message_conflict", "同一消息标识不能用于不同内容。")
            return replace(message, platform_msg_id=prepared["client_message_id"], parts=prior["input_parts"],
                           attachment_loader=None, attachment_error=original.get("attachment_error", ""))
        deadline = time.monotonic() + router.config.agent.deepagents.turn_timeout_seconds
        parts = message.parts or [{"type": "text", "text": message.text}]
        error = "media_unavailable" if message.attachment_error else ""
        if message.attachment_loader and not error:
            try:
                parts = message.attachment_loader(prepared["conversation_id"], deadline=deadline)
                if time.monotonic() >= deadline:
                    raise TimeoutError("media deadline")
            except Exception:
                error = "media_unavailable"
                parts = [{"type": "text", "text": message.text}]
        admitted = replace(message, platform_msg_id=prepared["client_message_id"], parts=parts,
                           attachment_loader=None, attachment_error=error, reception_budget_seconds=max(0, deadline - time.monotonic()))
        turn = store.accept(admitted, parts, prepared)
        if turn["fresh"] and on_accepted:
            try: on_accepted()
            except Exception: logging.getLogger(__name__).warning("IM acknowledgement failed; diagnostics omitted")
        return admitted


def message_allowed(router, message):
    personal = router.personal_reply_rule(message)
    if message.bot_instance.startswith("dws-personal:") and not personal:
        return False
    return bool(personal or message.platform not in {"dingtalk", "feishu"} or router.desktop_store.allows(
        message.platform, message.is_direct, message.chat_id, message.sender_id, message.sender_corp_id))
