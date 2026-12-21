"""Enterprise robot receiver. No personal IM subscription or group webhook token."""

from __future__ import annotations

from .group_context import quote as group_quote
from .answer_followup import intent as answer_intent

import logging
import asyncio
import queue
import threading
import uuid
from collections import deque
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path

import httpx

from .reply_delivery import deliver_reply, delivery_options
from .config_loader import Config, DingTalkConfig
from .desktop_store import DesktopStore
from .message_router import IncomingMessage
from .sender import DingTalkSender
from .im_attachments import deep_images_enabled, loop_media_enabled, dingtalk_image, image_loader, text_part

logger = logging.getLogger(__name__)


class DingTalkStreamBot:
    def __init__(self, config: DingTalkConfig, router, file_dir: str):
        self.config = config
        self.router = router
        self.file_dir = Path(file_dir)
        self.file_dir.mkdir(parents=True, exist_ok=True)
        self.sender = DingTalkSender(Config(dingtalk=config))
        self._pending = queue.Queue(maxsize=100)
        self._seen = deque(maxlen=2000)
        self._accepting = set()
        self._lock = threading.Lock()
        self._feedback = ThreadPoolExecutor(max_workers=1, thread_name_prefix="bot-reactions")
        self._reactions = {}
        runtime = vars(router).get("reply_runtime")
        if runtime is not None:
            bot = self.sender.robot_code
            runtime.worker.listeners["dingtalk", bot] = lambda route, state: self._feedback.submit(
                self._set_status, {"conversationId":route["chat_id"], "msgId":route["platform_msg_id"]}, state)

    def accept(self, data: dict) -> bool:
        """Queue before ACK; reject overload so DingTalk can redeliver."""
        robot_code = self.config.robot_code or self.config.app_key
        if data.get("robotCode") != robot_code:
            return True
        conversation_type = str(data.get("conversationType"))
        group = conversation_type == "2"
        if conversation_type not in {"1", "2"}:
            return True
        store = getattr(self.router, "desktop_store", None)
        if isinstance(store, DesktopStore):
            if not store.allows("dingtalk", not group, data.get("conversationId", ""),
                                data.get("senderStaffId", ""), data.get("senderCorpId", "")):
                return True
        else:
            if not group:
                identity = (data.get("senderCorpId"), data.get("senderStaffId"))
                allowed_users = {(u.get("corp_id"), u.get("user_id"))
                                 for u in self.config.allowed_direct_users
                                 if u.get("corp_id") and u.get("user_id")}
                if identity not in allowed_users:
                    return True
            elif self.config.allow_group_only:
                allowed = {g.get("conversation_id") for g in self.config.allowed_groups}
                if data.get("conversationId") not in allowed:
                    return True
        if group and self.config.only_reply_when_mentioned and data.get("isInAtList") is not True:
            return True
        key = (data.get("conversationId"), data.get("msgId"))
        if not all(key):
            return True
        from .reception_dispatcher import ReceptionDispatcher
        if deep_images_enabled(self.router) and isinstance(getattr(self.router, "dispatcher", None), ReceptionDispatcher):
            with self._lock:
                if key in self._seen:
                    return True
                if key in self._accepting or len(self._accepting) >= 64:
                    return False
                self._accepting.add(key)
            try:
                # _process durably admits text/controlled image parts before it
                # queues the model callback. The SDK ACK is after this commit.
                future = self._process(data)
                if vars(self.router).get("reply_runtime") is None:
                    self._feedback.submit(self._set_status, data, "received")
                    if future is not None:
                        self._feedback.submit(self._set_status, data, "thinking")
                if future is not None:
                    def finish(done):
                        state = "failed" if done.cancelled() or done.exception() else "done"
                        if state == "done" and done.result() == "queued_for_delivery":
                            return
                        self._feedback.submit(self._set_status, data, state)
                    future.add_done_callback(finish)
                with self._lock:
                    self._seen.append(key)
                return True
            except Exception:
                logger.warning("Bot durable admission failed; platform may redeliver")
                return False
            finally:
                with self._lock:
                    self._accepting.discard(key)
        revision = None
        if not group and isinstance(store, DesktopStore):
            from .project_workspace import queued_revision
            revision = queued_revision(store, "dingtalk_dm")
        with self._lock:
            if key in self._seen:
                return True
            if self._pending.full():
                return False
            # Submit before waking the worker so received/thinking/done stay ordered.
            self._feedback.submit(self._set_status, data, "received")
            try:
                self._pending.put_nowait((dict(data), revision))
            except queue.Full:
                return False
            self._seen.append(key)
        logger.info("Bot message accepted: chat_id=%s msg_id=%s", *key)
        return True

    # emotionName expects the display name, not the catalog's emotionId.
    _STATUS_EMOJI = {"received": "收到", "thinking": "思考",
                     "done": "Done", "failed": "流汗"}

    def _set_status(self, data: dict, state: str) -> None:
        key = (data["conversationId"], data["msgId"])
        emoji = self._STATUS_EMOJI[state]
        try:
            if not self.sender.react_to_message(*key, emoji):
                logger.warning("Bot reaction failed: msg_id=%s state=%s", key[1], state)
                return
            previous = self._reactions.get(key)
            self._reactions[key] = emoji
            if previous and previous != emoji:
                if not self.sender.react_to_message(*key, previous, recall=True):
                    logger.warning("Bot previous reaction recall failed: msg_id=%s", key[1])
            logger.info("Bot reaction updated: msg_id=%s state=%s", key[1], state)
        except Exception as error:
            logger.warning("Bot reaction error: msg_id=%s state=%s error=%s",
                           key[1], state, type(error).__name__)
        finally:
            if state in ("done", "failed"):
                self._reactions.pop(key, None)

    def _download(self, code: str, name: str) -> str:
        response = httpx.post(
            "https://api.dingtalk.com/v1.0/robot/messageFiles/download",
            headers=self.sender._headers(),
            json={"robotCode": self.sender.robot_code, "downloadCode": code},
            timeout=15,
        )
        response.raise_for_status()
        url = response.json()["downloadUrl"]
        # Unique basename prevents callback filenames escaping or overwriting storage.
        path = self.file_dir / f"{uuid.uuid4().hex}_{Path(name).name}"
        with httpx.stream("GET", url, timeout=60, follow_redirects=True) as stream:
            stream.raise_for_status()
            try:
                with path.open("wb") as f:
                    size = 0
                    for chunk in stream.iter_bytes():
                        size += len(chunk)
                        if size > 30 * 1024 * 1024:
                            raise ValueError("DingTalk attachment exceeds 30 MB")
                        f.write(chunk)
            except Exception:
                path.unlink(missing_ok=True)
                raise
        return str(path)

    def _process(self, data: dict, revision: int | None = None) -> None:
        group = str(data.get("conversationType")) == "2"
        store = getattr(self.router, "desktop_store", None)
        if isinstance(store, DesktopStore) and not store.allows("dingtalk", not group, data.get("conversationId", ""),
                                                  data.get("senderStaffId", ""), data.get("senderCorpId", "")):
            return
        user = data.get("senderStaffId", "")
        chat = data["conversationId"]
        if not group and not user:
            raise ValueError("Bot direct messages require senderStaffId")
        kind = data.get("msgtype", "")
        content = data.get("content") or {}
        text = (data.get("text") or {}).get("content", "").strip()
        files = []
        loader = None
        route_text = text
        if kind == "richText":
            route_text = "".join(part.get("text", "") for part in content.get("richText", [])
                                 if isinstance(part, dict) and isinstance(part.get("text"), str))
        if deep_images_enabled(self.router) or loop_media_enabled(self.router, route_text):
            specs = []
            if kind == "text":
                text = (data.get("text") or {}).get("content", "")
                specs = [text_part(text)]
            elif kind in ("picture", "file"):
                specs = [{"type": "image" if kind == "picture" else "file", "download_code": content.get("downloadCode"),
                          "name": content.get("fileName") or "attachment"}]
            elif kind == "richText":
                for part in content.get("richText", []):
                    if not isinstance(part, dict):
                        specs.append({"type": "unsupported"})
                    elif part.get("type") in ("picture", "image") or part.get("downloadCode"):
                        specs.append({"type": "image" if part.get("type") in ("picture", "image") else "file", "download_code": part.get("downloadCode"),
                                      "name": part.get("fileName") or "attachment"})
                    elif isinstance(part.get("text"), str):
                        specs.append(text_part(part["text"]))
                    else:
                        specs.append({"type": "unsupported"})
                text = "".join(p.get("text", "") for p in specs)
            else:
                specs = [{"type": "unsupported"}]
            if not specs or (kind == "text" and not text.strip()):
                return
            identity = f"dingtalk:{self.sender.robot_code}:{chat}:{data['msgId']}"
            loader = image_loader(self.router, identity, specs,
                                  lambda part, deadline: dingtalk_image(self.sender, part, deadline))
        elif kind in ("picture", "file"):
            code = content.get("downloadCode")
            if not code:
                raise ValueError("Attachment has no downloadCode")
            files.append(self._download(code, content.get("fileName") or "attachment.bin"))
        elif kind == "richText":
            parts = content.get("richText", [])
            text = "".join(p.get("text", "") for p in parts).strip()
            for part in parts:
                if part.get("downloadCode"):
                    files.append(self._download(part["downloadCode"], "image.bin"))
        elif kind != "text":
            self._send_text(group, chat, user, "目前支持文本、图片和文件消息。", data["msgId"], text)
            return
        if not text and not files and loader is None:
            return
        message = IncomingMessage(
            platform="dingtalk", text=text, msg_type=kind, chat_id=chat,
            sender_id=user or data.get("senderId", ""),
            sender_name=data.get("senderNick", ""), local_files=files,
            reply_to_msg_id=(group_quote(data) or group_quote(data.get('text')) or group_quote(content)) if group or answer_intent(text) else "",
            platform_msg_id=data["msgId"], bot_instance=self.sender.robot_code,
            is_direct=not group, sender_corp_id=data.get("senderCorpId", ""),
            attachment_loader=loader, raw=data, queued_revision=revision,
            chat_title=(data.get("conversationTitle") or "") if group else "",
        )
        inbox = vars(self.router).get("ding_inbox")
        if inbox and inbox.control(message):
            return
        from .reception_dispatcher import dispatch_reply
        def deliver(reply):
            if getattr(reply, "project_recall", None):
                from .work_ledger import recall_still_allowed
                if not recall_still_allowed(self.router.agent_routing, message, reply):
                    return False
            def send_file(path):
                result = (self.sender.send_file_to_group(chat, path) if group
                          else self.sender.send_file_to_user(user, path))
                return result.success
            deliver_reply(reply,
                          lambda body: self._send_text(group, chat, user, body, data["msgId"], text or "[图片或文件]"),
                          send_file, **delivery_options(self.router))
            logger.info("Bot reply completed: msg_id=%s files=%d", data["msgId"], len(reply.file_paths))
        if vars(self.router).get("reply_runtime") is not None:
            def acknowledge():
                self._feedback.submit(self._set_status, data, "received")
                self._feedback.submit(self._set_status, data, "thinking")
            return dispatch_reply(self.router, message, deliver, on_accepted=acknowledge)
        return dispatch_reply(self.router, message, deliver)

    def _send_text(self, group: bool, chat: str, user: str, text: str, message_id: str = "",
                   original_text: str = "") -> None:
        result = (self.sender.reply_to_group_message(chat, message_id, text) if group
                  else self.sender.reply_to_direct_message(user, original_text, text))
        if not result.success:
            raise RuntimeError("Bot text delivery failed")
        remote = getattr(result, "remote_id", "")
        if group and isinstance(remote, str) and remote:
            from .group_context import link
            link(self.router, self.sender.robot_code, chat, message_id, remote)

    def _work(self) -> None:
        while True:
            data = self._pending.get()
            try:
                self._process_queued(*data)
            finally:
                self._pending.task_done()

    def _process_queued(self, data: dict, revision: int | None = None) -> None:
        self._feedback.submit(self._set_status, data, "thinking")
        try:
            self._process(data, revision)
        except Exception as error:
            # HTTP exceptions may contain signed URLs; log safe metadata only.
            logger.error("Bot message failed: msg_id=%s error=%s",
                         data.get("msgId"), type(error).__name__)
            self._feedback.submit(self._set_status, data, "failed")
        else:
            self._feedback.submit(self._set_status, data, "done")

    def start(self) -> None:
        import dingtalk_stream

        bridge = self

        class Handler(dingtalk_stream.ChatbotHandler):
            async def process(self, message):
                if await asyncio.to_thread(bridge.accept, message.data):
                    return dingtalk_stream.AckMessage.STATUS_OK, "OK"
                return dingtalk_stream.AckMessage.STATUS_SYSTEM_EXCEPTION, "busy"

        # SDK INFO logs include connection tickets. Keep that logger silent.
        sdk_logger = logging.Logger("im_bridge.stream_sdk")
        from .channel_status import SafeStreamLog
        def report(state, detail):
            status = getattr(self.router, "channel_status", None)
            if status: status.set("dingtalk", state, detail)
        sdk_logger.addHandler(SafeStreamLog(report))
        sdk_logger.propagate = False
        client = dingtalk_stream.DingTalkStreamClient(
            dingtalk_stream.Credential(self.config.app_key, self.config.app_secret),
            logger=sdk_logger,
        )
        def open_connection():
            import requests
            report("connecting", "正在建立钉钉连接")
            try:
                response = requests.post(client.OPEN_CONNECTION_API, json={
                    "clientId": self.config.app_key,
                    "clientSecret": self.config.app_secret,
                    "subscriptions": [{"type": "CALLBACK", "topic": self.config.stream_topic}],
                    "ua": "harness-stream",
                }, timeout=(5, 15))
                if response.status_code in (401, 403):
                    report("failed", "钉钉鉴权失败，请检查应用凭证与发布配置")
                    return None
                response.raise_for_status()
                result = response.json()
                if not result.get("endpoint") or not result.get("ticket"):
                    raise ValueError("Missing connection fields")
                return result
            except Exception as error:
                report("failed", "无法获取钉钉连接地址，请检查网络和系统代理；正在自动重试")
                logger.warning("DingTalk connection request failed: %s", type(error).__name__)
                return None
        client.open_connection = open_connection
        original_keepalive = client.keepalive

        async def keepalive(ws, ping_interval=60):
            # Called by the SDK only after the WebSocket handshake succeeds.
            logger.info("Enterprise DingTalk Stream connected: robot_code=%s", self.sender.robot_code)
            report("online", "钉钉长连接已建立，可接收消息")
            try:
                await original_keepalive(ws, ping_interval)
            finally:
                # An older keepalive task must not overwrite a newer connection.
                if client.websocket is ws:
                    report("connecting", "钉钉连接中断，正在自动重连")

        client.keepalive = keepalive
        client.register_callback_handler(self.config.stream_topic, Handler())
        threading.Thread(target=self._work, name="dingtalk-bot-worker", daemon=True).start()
        logger.info("Starting enterprise DingTalk Stream receiver")
        client.start_forever()
