"""Opt-in user-account replies alongside the existing enterprise receiver."""
from __future__ import annotations

import hashlib
import json
import logging
import subprocess
import threading

from .dingtalk_bot import DingTalkBot
from .desktop_store import DesktopStore
from .message_router import IncomingMessage
from .reply_attribution import signed_text
from .reply_delivery import chunks
from .im_attachments import deep_images_enabled, dws_message_loader
from .output_guard import contains_private_output

logger = logging.getLogger(__name__)
AT_EVENT = "user_im_message_receive_at"

# user_visible_error also covers local setup and routing diagnostics. Only
# fixed, recipient-actionable attachment notices may be sent as the owner.
_PUBLIC_ATTACHMENT_NOTICES = frozenset({
    "图片无法读取，请重新发送原图。",
    "未能取得图片，请重新发送原图。",
    "图片读取超时，请稍后重新发送。",
    "图片无法读取或超出本轮图片限制，请重新上传；未生成看图结论。",
})


class PersonalReplyBot(DingTalkBot):
    def __init__(self, config, router, file_dir, rules):
        super().__init__(config, router, file_dir)
        self.rules = {rule.conversation_id: rule for rule in rules}
        self.owner = rules[0]
        self._profile = self.owner.profile
        self._self_open_dingtalk_id = self.owner.open_dingtalk_id
        self._lifecycle_lock = threading.Lock()
        self.status_key = "dingtalk-personal:" + hashlib.sha256(self._profile.encode()).hexdigest()[:12]

    def _status(self, state, detail):
        status = getattr(self.router, "channel_status", None)
        if status:
            status.set(self.status_key, state, detail)

    def _verify_owner(self, *, runner=None):
        rc, out, _ = (runner or self._dws_run)(["auth", "status", "-f", "json"], timeout=15)
        try:
            obj = json.loads(out)
            valid = (rc == 0 and obj.get("authenticated") is True
                     and obj.get("user_id") == self.owner.user_id
                     and obj.get("corp_id", "") + ":" + obj.get("user_id", "") == self._profile)
        except (ValueError, TypeError):
            valid = False
        if not valid:
            raise RuntimeError("个人回复账号未登录或身份与规则不一致")

    def start(self):
        self._status("connecting", "正在验证个人回复账号")
        try:
            self._verify_owner()
            self._check_interrupted()
            # The platform's at-me event is the authoritative mention signal.
            # Other groups are discarded before logging, storage or agent invocation.
            with self._lifecycle_lock:
                if self._stop.is_set():
                    return
                self._process = subprocess.Popen(
                    self._dws_base_args() + ["event", "+listen-im", "--kind", "at-me", "-f", "ndjson"],
                    stdin=subprocess.PIPE, stdout=subprocess.PIPE, stderr=subprocess.PIPE,
                    text=True, bufsize=1, start_new_session=True)
            reader = threading.Thread(target=self._read_lifecycle, daemon=True)
            reader.start()
            self._read_stdout(self._process, "personal")
            self._process.wait()
        finally:
            self._status("stopped" if self._stop.is_set() else "failed", "个人回复接收器已停止")

    def _read_stdout(self, proc, label):
        # Deep reception already has its own durable admission and dispatcher.
        if deep_images_enabled(self.router) or len(self.rules) < 2:
            return super()._read_stdout(proc, label)
        from .reception_dispatcher import ReceptionDispatcher
        from concurrent.futures import FIRST_COMPLETED, wait
        # A completed future may still be in dispatcher cleanup on each worker.
        dispatcher = ReceptionDispatcher(workers=4, capacity=64 + 4)
        pending = set()

        def submit(event):
            group = event.get("conversation_id") if isinstance(event, dict) else None
            if group not in self.rules and vars(self.router).get("ding_inbox"):
                self._handle_event(event)
                return
            if not isinstance(group, str) or group not in self.rules:
                return
            # Backpressure rather than discarding callbacks on saturation.
            while len(pending) >= 64:
                _, remaining = wait(pending, return_when=FIRST_COMPLETED)
                pending.intersection_update(remaining)
            if self._stop.is_set():
                return
            rule = self.rules[group]
            mid = event.get("message_id")
            sender = event.get("sender_open_dingtalk_id")
            if (event.get("type") != AT_EVENT or not isinstance(mid, str) or not mid
                    or not sender or sender == rule.open_dingtalk_id
                    or not isinstance(event.get("content"), str) or not event["content"].strip()):
                return
            store = getattr(self.router, "desktop_store", None)
            source = self._prefix(rule) + mid
            try:
                if isinstance(store, DesktopStore):
                    with store.connect() as db:
                        db.execute("INSERT OR IGNORE INTO personal_delivery VALUES (?, 'queued')", (source,))
            except Exception:
                self._report("reply_failed")
                raise

            def process():
                try:
                    self._handle_event(event)
                    if isinstance(store, DesktopStore):
                        with store.connect() as db:
                            db.execute("DELETE FROM personal_delivery WHERE source=? AND state='queued'", (source,))
                except Exception:
                    logger.error("Personal reception failed; diagnostics omitted")
            pending.add(dispatcher.submit(group, process))

        try:
            super()._read_stdout(proc, label, handle=submit)
        finally:
            wait(pending)
            dispatcher.stop()

    def _read_lifecycle(self):
        for line in self._process.stderr:
            if "[event] ready" in line:
                self._status("online", "个人 @ 消息订阅已就绪")
                logger.info("Personal reply subscription ready")
            # Never persist raw CLI output, tickets or unrelated message content.

    def stop(self):
        with self._lifecycle_lock:
            self._stop.set()
            process = self._process
        if process and process.poll() is None:
            process.terminate()  # CLI SIGTERM cancels only this owned subscription.
            try:
                process.wait(timeout=10)
            except subprocess.TimeoutExpired:
                logger.error("Personal reply consumer did not stop within grace period")

    @staticmethod
    def _prefix(rule):
        msg = IncomingMessage("dingtalk", "", "text", rule.conversation_id, "",
                              bot_instance=rule.bot_instance)
        return DesktopStore.conversation_id(msg) + ":"

    def _report(self, code):
        status = getattr(self.router, "channel_status", None)
        if status:
            status.activity(self.status_key, result=code)

    def _check_interrupted(self):
        store = getattr(self.router, "desktop_store", None)
        if not isinstance(store, DesktopStore):
            return
        with store.connect() as db:
            for rule in self.rules.values():
                prefix = self._prefix(rule) + "*"
                # Queued identifiers carry no body. A platform redelivery is safe
                # until receive() creates the durable user row in one transaction.
                if db.execute("DELETE FROM personal_delivery WHERE source GLOB ? AND state='queued'",
                              (prefix,)).rowcount:
                    self._report("reply_failed")
                if db.execute("""UPDATE personal_delivery SET state='unknown'
                        WHERE source GLOB ? AND state IN ('received','generated','sending')""",
                              (prefix,)).rowcount:
                    self._report("delivery_unconfirmed")

    def _handle_event(self, event):
        if not isinstance(event, dict) or event.get("type") != AT_EVENT:
            return
        inbox = vars(self.router).get("ding_inbox")
        if inbox and inbox.receive(self._profile, event):
            return
        rule = self.rules.get(event.get("conversation_id"))
        sender = event.get("sender_open_dingtalk_id")
        # Reaction and quote APIs require an actual message ID, never an event ID.
        msg_id = event.get("message_id")
        text = event.get("content")
        deep_mode = deep_images_enabled(self.router)
        if deep_mode and text is None:
            text = ""  # Image-only events still resolve the exact original message.
        if (not rule or not sender or sender == rule.open_dingtalk_id or not msg_id
                or not isinstance(text, str) or (not deep_mode and not text.strip())):
            return
        with self._seen_lock:
            key = (rule.conversation_id, msg_id)
            if key in self._seen_msg_ids:
                return
            self._seen_msg_ids.append(key)
        msg = IncomingMessage(platform="dingtalk", text=text, msg_type="text",
            chat_id=rule.conversation_id, sender_id=sender, sender_name=event.get("sender") or "",
            bot_instance=rule.bot_instance, platform_msg_id=msg_id, raw=event,
            attachment_loader=(dws_message_loader(self, msg_id, rule.conversation_id, text)
                               if deep_mode else None))
        from .reception_dispatcher import dispatch_reply
        store = getattr(self.router, "desktop_store", None)
        tracked = isinstance(store, DesktopStore) and not deep_mode
        source = self._prefix(rule) + str(msg_id)
        attempted = False
        alerted = False

        def report_failure(code):
            nonlocal alerted
            alerted = True
            self._report(code)

        def deliver(response):
            if response.status == "failed" and response.text not in _PUBLIC_ATTACHMENT_NOTICES:
                report_failure("reply_failed")
                return False
            try:
                return send(response)
            except Exception:
                # Delivery may be partial. Alert locally without resending any chunk.
                report_failure("delivery_unconfirmed")
                raise

        def send(response):
            nonlocal attempted
            # Failures belong in local history; do not send internal errors as the owner.
            visible_attachment_error = (
                getattr(response, "user_visible_error", False) is True
                and response.text in _PUBLIC_ATTACHMENT_NOTICES
            )
            if (self._stop.is_set() or not response.text
                    or (response.status == "failed" and not visible_attachment_error)
                    or contains_private_output(response.text, response.file_paths)):
                return
            self._verify_owner()
            if self._stop.is_set() or self.router.personal_reply_rule(msg) != rule:
                if tracked:
                    with store.connect() as db:
                        db.execute("UPDATE personal_delivery SET state='blocked' WHERE source=? AND state='generated'",
                                   (source,))
                report_failure("reply_failed")
                return False
            if tracked:
                with store.connect() as db:
                    # Commit before invoking the platform. Never take over a prior send.
                    db.execute("INSERT OR IGNORE INTO personal_delivery VALUES (?, 'generated')", (source,))
                    if not db.execute("UPDATE personal_delivery SET state='sending' "
                                      "WHERE source=? AND state='generated'", (source,)).rowcount:
                        return False
            attempted = True
            for index, part in enumerate(chunks(signed_text(response.text, response.reply_footer))):
                if self._stop.is_set() or self.router.personal_reply_rule(msg) != rule:
                    raise RuntimeError("个人回复授权已变化，已停止投递")
                key = hashlib.sha256(f"{rule.bot_instance}:{rule.conversation_id}:{msg_id}:{index}".encode()).hexdigest()
                rc, out, _ = self._dws_run([
                    "chat", "+messages-reply", "--as", "user", "--group", rule.conversation_id,
                    "--message-id", msg_id, "--content", part,
                    "--idempotency-key", key, "--yes", "-f", "json"], timeout=30)
                try:
                    result = json.loads(out)
                except ValueError:
                    result = {}
                if rc or not self._send_accepted(result):
                    raise RuntimeError("个人回复发送失败或状态不明，请核对后处理；不会自动重发")
                logger.info("Personal reply send request accepted")
            if tracked:
                with store.connect() as db:
                    db.execute("UPDATE personal_delivery SET state='confirmed' WHERE source=? AND state='sending'",
                               (source,))
            return True
        try:
            routing = getattr(self.router, "agent_routing", None)
            acknowledge = None if getattr(routing, "loop", None) else lambda: self._acknowledge(msg)
            return dispatch_reply(self.router, msg, deliver, on_accepted=acknowledge)
        except Exception:
            if not alerted:
                report_failure("delivery_unconfirmed" if attempted else "reply_failed")
            if attempted and tracked:
                with store.connect() as db:
                    db.execute("UPDATE personal_delivery SET state='unknown' WHERE source=? AND state='sending'",
                               (source,))
            if not attempted:
                # The durable receive key still rejects any already committed duplicate.
                with self._seen_lock:
                    try:
                        self._seen_msg_ids.remove(key)
                    except ValueError:
                        pass
            raise

    def _acknowledge(self, msg):
        if self._stop.is_set():
            return
        self._verify_owner()
        if self._stop.is_set():
            return
        rc, out, _ = self._dws_run([
            "chat", "+messages-add-emoji", "--conversation-id", msg.chat_id,
            "--msg-id", msg.platform_msg_id, "--emoji", "收到", "--yes", "-f", "json"], timeout=10)
        try:
            result = json.loads(out)
        except ValueError:
            result = {}
        if rc or not self._send_accepted(result):
            raise RuntimeError("收到表情未确认成功")

    @staticmethod
    def _send_accepted(result):
        if not isinstance(result, dict) or not result:
            return False
        if result.get("success") is False or result.get("ok") is False or result.get("failedCount", 0):
            return False
        for key in ("result", "data"):
            if isinstance(result.get(key), dict):
                return PersonalReplyBot._send_accepted(result[key])
        return (result.get("success") is True or result.get("ok") is True
                or bool(result.get("openTaskId") or result.get("openMessageId")))


def start_personal_replies(config, router):
    if not config.dingtalk.enabled or config.dingtalk.mode != "stream":
        return []
    grouped = {}
    for rule in config.dingtalk.personal_reply_rules:
        grouped.setdefault(rule.profile, []).append(rule)
    threads = []
    for rules in grouped.values():
        bot = PersonalReplyBot(config.dingtalk, router, config.server.file_storage, rules)

        def run(receiver=bot):
            try:
                receiver.start()
            except Exception:
                logger.error("Personal reply receiver failed; verify account and subscription status")

        thread = threading.Thread(target=run, name="dingtalk-personal", daemon=True)
        thread.receiver = bot
        thread.start()
        threads.append(thread)
    return threads
