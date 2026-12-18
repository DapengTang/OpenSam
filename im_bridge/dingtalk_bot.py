"""DingTalk bot - receives messages via DWS CLI, replies via DWS or API.

Uses dingtalk-workspace-cli (dws) for message receive/send:
  - Receiving: `dws event consume message -f ndjson` (Stream WebSocket)
  - Sending text: `dws chat message send --chat-id/--user-id --text`
  - Sending files: falls back to DingTalk API (needs app_key/app_secret)

Prerequisites:
  1. Install DWS:  npm install -g dingtalk-workspace-cli
  2. Login:        dws auth login
  3. (Optional)    dws auth login --client-id <appKey> --client-secret <appSecret>
                   for self-built app mode (enables file API operations)
"""

from __future__ import annotations

from .group_context import quote as group_quote
from .answer_followup import intent as answer_intent

import json
import logging
import os
import re
import shutil
import subprocess
import threading
import time
from collections import deque
from pathlib import Path

import httpx

from .reply_delivery import deliver_reply, delivery_options
from .config_loader import DingTalkConfig
from .desktop_store import DesktopStore
from .message_router import IncomingMessage, OutgoingMessage
from .im_attachments import loop_media_enabled, bounded_cli_read, deep_images_enabled, dws_message_loader

logger = logging.getLogger(__name__)

DINGTALK_BASE = "https://api.dingtalk.com"


class DingTalkBot:
    """DingTalk bot using DWS CLI for message receive and send."""

    def __init__(self, config: DingTalkConfig, router, file_dir: str):
        self.config = config
        self.router = router
        self.file_dir = Path(file_dir)
        self.file_dir.mkdir(parents=True, exist_ok=True)
        self._dws_path = config.dws_path or "dws"
        self._profile = config.profile or ""
        self._process: subprocess.Popen | None = None
        self._stop = threading.Event()
        self._self_open_dingtalk_id: str = ""
        # For file API operations (optional, used when app_key/app_secret are set)
        self._access_token: str | None = None
        self._token_expires = 0.0
        # Deduplication: track recently processed message IDs to prevent double processing
        self._seen_msg_ids: deque = deque(maxlen=200)
        self._seen_lock = threading.Lock()
        runtime = vars(router).get("reply_runtime")
        if runtime is not None and config.mode == "dws":
            runtime.worker.listeners["dingtalk", self._dws_path] = lambda route, state: self._react_status(
                route["chat_id"], route["platform_msg_id"], state)

    # --- DWS helpers ---

    def _dws_base_args(self) -> list[str]:
        args = [self._dws_path]
        if self._profile:
            args.extend(["--profile", self._profile])
        return args

    def _dws_run_bounded(self, args, deadline):
        """P2 loader lookups share its deadline and own their entire process tree."""
        return bounded_cli_read(self._dws_base_args() + args, deadline)

    def _dws_run(self, args: list[str], timeout: int = 30) -> tuple[int, str, str]:
        """Run a DWS command, return (returncode, stdout, stderr)."""
        cmd = self._dws_base_args() + args
        try:
            result = subprocess.run(
                cmd, capture_output=True, text=True, timeout=timeout,
            )
            return result.returncode, result.stdout.strip(), result.stderr.strip()
        except FileNotFoundError:
            logger.error("DWS not found at %s. Install: npm install -g dingtalk-workspace-cli", self._dws_path)
            return 1, "", "dws not found"
        except subprocess.TimeoutExpired:
            logger.error('DWS command timed out')
            return 1, "", "timeout"

    def _check_dws_available(self) -> bool:
        """Check DWS is installed and authenticated."""
        rc, out, err = self._dws_run(["auth", "status", "-f", "json"], timeout=10)
        if rc != 0:
            logger.error('DWS auth check failed')
            return False
        if "logged in" in out.lower() or "valid" in out.lower() or "refresh" in out.lower():
            return True
        logger.error("DWS not logged in. Run: dws auth login")
        return False

    def _detect_self(self) -> None:
        """Detect current user's openDingTalkId to filter out self-sent messages."""
        try:
            # Get current user_id from auth status
            rc, out, _ = self._dws_run(["auth", "status", "-f", "json"])
            if rc != 0:
                return
            status = json.loads(out)
            user_id = status.get("user_id", "")
            user_name = status.get("user_name", "")
            if not user_id:
                return

            # Search for the user to get openDingTalkId
            rc, out, _ = self._dws_run([
                "contact", "user", "search",
                "--query", user_name,
                "-f", "json",
            ])
            if rc != 0:
                return
            result = json.loads(out)
            users = result.get("result", [])
            for u in users:
                if u.get("userId") == user_id:
                    oid = u.get("openDingTalkId", "")
                    if oid:
                        self._self_open_dingtalk_id = oid
                        logger.info("DingTalk self user: %s (openDingTalkId=%s)",
                                    user_name, oid)
                        return
        except Exception:
            logger.debug("Failed to detect self openDingTalkId, self-filtering disabled")

    # --- Message receiving ---

    def start(self) -> None:
        """Start receiving messages via dws event consume."""
        if not shutil.which(self._dws_path):
            logger.error(
                "DWS not found. Install: npm install -g dingtalk-workspace-cli"
            )
            return

        if not self._check_dws_available():
            return

        # Detect current user's openDingTalkId to skip self-sent messages
        self._detect_self()

        # DWS separates user-class and group-class events into different processes
        user_keys = [
            "user_im_message_receive_o2o_all",   # all 1-on-1 messages
            "user_im_message_receive_at",         # @ mentions in groups
        ]
        group_keys = [
            "user_im_message_receive_group_all",  # all group messages
        ]

        procs = []
        for keys, label in [(user_keys, "user"), (group_keys, "group")]:
            cmd = self._dws_base_args() + [
                "event", "consume", *keys, "--flatten", "-f", "ndjson",
            ]
            logger.info("Starting DWS %s event consumer: %s", label, " ".join(keys))
            try:
                # New session/process group so stop() can kill the entire
                # tree (dws wrapper + node child); otherwise children survive
                # as orphans and keep competing for the same event subscription.
                p = subprocess.Popen(
                    cmd,
                    stdout=subprocess.PIPE,
                    stderr=subprocess.PIPE,
                    text=True,
                    bufsize=1,
                    start_new_session=True,
                )
                procs.append((p, label))
            except Exception:
                logger.error("Failed to start DWS event consumer")

        if not procs:
            return

        self._process = procs[0][0]  # primary process for stop()
        self._consumer_procs = procs

        # Start stderr readers for all processes
        for p, label in procs:
            t = threading.Thread(target=self._read_stderr_named, args=(p, label), daemon=True)
            t.start()

        # Read NDJSON from all processes concurrently
        threads = []
        for p, label in procs:
            t = threading.Thread(target=self._read_stdout, args=(p, label), daemon=True)
            t.start()
            threads.append(t)

        # Wait until stop
        for t in threads:
            t.join()

        self._kill_consumers(procs)
        logger.info("DingTalk bot stopped")

    @staticmethod
    def _kill_consumers(procs) -> None:
        """Kill all consumer processes and their entire process groups."""
        import signal as _signal
        for p, _ in procs:
            if not p:
                continue
            try:
                os.killpg(os.getpgid(p.pid), _signal.SIGTERM)
            except (ProcessLookupError, PermissionError, OSError):
                pass
        for p, _ in procs:
            try:
                p.wait(timeout=5)
            except Exception:
                try:
                    os.killpg(os.getpgid(p.pid), _signal.SIGKILL)
                except (ProcessLookupError, PermissionError, OSError):
                    p.kill()

    def _read_stderr(self) -> None:
        """Log DWS stderr output."""
        if not self._process or not self._process.stderr:
            return
        for line in self._process.stderr:
            line = line.strip()
            if line:
                logger.debug('dws diagnostic output omitted')

    def _read_stderr_named(self, proc, label: str) -> None:
        """Log DWS stderr output for a named process."""
        if not proc or not proc.stderr:
            return
        for line in proc.stderr:
            line = line.strip()
            if line:
                logger.debug('DWS diagnostic output omitted')

    def _read_stdout(self, proc, label: str, *, handle=None) -> None:
        """Read NDJSON lines from a DWS process stdout."""
        if not proc or not proc.stdout:
            return
        try:
            for line in proc.stdout:
                if self._stop.is_set():
                    break
                line = line.strip()
                if not line:
                    continue
                try:
                    event = json.loads(line)
                except json.JSONDecodeError:
                    logger.debug('Non-JSON DWS output omitted')
                    continue
                try:
                    (handle or self._handle_event)(event)
                except Exception:
                    logger.error("Error handling DWS event")
        except Exception:
            logger.error("DWS event stream error")

    def _handle_event(self, event: dict) -> None:
        """Parse a DWS NDJSON event and route to MessageRouter."""
        deep_mode = deep_images_enabled(self.router)
        if not deep_mode:
            logger.info('DWS event received')

        # DWS events may be flat or nested; handle both
        data = event.get("data", event)

        # DWS may return data as a JSON string instead of a dict
        if isinstance(data, str):
            try:
                data = json.loads(data)
            except json.JSONDecodeError:
                logger.error('Cannot parse DWS data field as JSON')
                return

        if not isinstance(data, dict):
            logger.error('DWS event data has invalid type')
            return

        # With --flatten, DWS events have these top-level fields:
        #   type, message_id, conversation_id, sender, sender_open_dingtalk_id,
        #   content (text string), timestamp, event_id, subscribe_id
        event_type = data.get("type", "")

        # Determine message type and content
        content_raw = data.get("content", "")
        if isinstance(content_raw, str):
            text = content_raw
        else:
            text = str(content_raw) if content_raw else ""

        # For flattened events, content is plain text; msg_type is inferred
        msg_type = "text"
        local_files: list[str] = []

        # Check if content contains image/file references (markdown format)
        # Images in flattened content look like: ![alt](mediaId=@xxx)
        # Files in flattened content look like: [filename](mediaId=@xxx)
        deep_mode = deep_mode or loop_media_enabled(self.router, text)
        media_ids = re.findall(r'mediaId=([^)\s]+)', text)
        if media_ids and not deep_mode:
            # Try to determine if it's an image or file
            if "图片消息" in text or "imageContent" in text:
                msg_type = "picture"
            else:
                msg_type = "file"
            # Note: downloading files from DWS personal mode may need API credentials
            for mid in media_ids[:1]:  # Only process first media for now
                path = self._download_media(mid, msg_type)
                if path:
                    local_files.append(path)
            # Strip markdown media references from text for cleaner processing
            text = re.sub(r'!\[.*?\]\(mediaId=[^)]+\)', '', text)
            text = re.sub(r'\[.*?\]\(mediaId=[^)]+\)', '', text)
            text = re.sub(r'<imageContent>.*?</imageContent>', '', text, flags=re.DOTALL)
            text = text.strip()

        chat_id = data.get("conversation_id") or data.get("chat_id") or ""
        sender_id = data.get("sender_open_dingtalk_id") or data.get("sender_id") or ""
        sender_nick = data.get("sender") or data.get("sender_nick") or ""
        msg_id = data.get("message_id") or data.get("msg_id") or ""
        if deep_mode and (not msg_id or not chat_id or not sender_id):
            return

        # Deduplication: skip if this message was already processed
        # (DWS may deliver the same message via multiple event streams)
        if msg_id:
            with self._seen_lock:
                if msg_id in self._seen_msg_ids:
                    logger.debug("Skipping duplicate message: %s", msg_id)
                    return
                self._seen_msg_ids.append(msg_id)

        # Skip webhook robot's own replies to prevent loops.
        # Webhook replies carry the robot name in sender nick and a "[name]" prefix in text.
        robot_name = self.config.webhook_robot_name or ""
        if robot_name:
            if robot_name in sender_nick or text.startswith(f"[{robot_name}]"):
                logger.debug("Skipping webhook robot's own reply: %s", msg_id)
                return

        # Self-message filter: configurable via allow_self_messages.
        # When enabled, the DWS account owner can @ the robot to test.
        if self._self_open_dingtalk_id and sender_id == self._self_open_dingtalk_id:
            if not getattr(self.config, "allow_self_messages", False):
                logger.debug("Skipping self-sent message: %s", msg_id)
                return
            logger.info("Processing self-sent message (allow_self_messages=true): %s", msg_id)

        # Determine if group chat from event type
        is_group = "group" in event_type or "at" in event_type

        store = getattr(self.router, "desktop_store", None)
        if isinstance(store, DesktopStore):
            if not store.allows("dingtalk", not is_group, chat_id, str(sender_id)):
                return
        else:
            # Group chat allow-list filter
            if self.config.allow_group_only:
                if not is_group:
                    logger.debug("Skipping non-group message (allow_group_only enabled): %s", msg_id)
                    return
                groups = self.config.allowed_groups or []
                allowed_ids = {
                    g.get("conversation_id", "") for g in groups
                    if g.get("conversation_id")
                }
                if chat_id not in allowed_ids:
                    logger.debug("Skipping group message not in allow-list: chat=%s", chat_id)
                    return

        # @mention-only filter for group chats
        if is_group and self.config.only_reply_when_mentioned:
            # Build list of keywords to match: robot name + mention_keywords + self name
            keywords = []
            if self.config.webhook_robot_name:
                keywords.append(self.config.webhook_robot_name)
            keywords.extend(self.config.mention_keywords)
            # Also match self (current user) via receive_at event
            is_mentioned = "receive_at" in event_type or "@机器人" in text
            for kw in keywords:
                if kw and kw in text:
                    is_mentioned = True
                    break
            if not is_mentioned:
                logger.debug("Skipping group message without @mention: %s", msg_id)
                return

        if not text and not local_files and not deep_mode:
            return

        incoming = IncomingMessage(
            platform="dingtalk",
            text=text,
            msg_type=msg_type,
            chat_id=chat_id,
            sender_id=str(sender_id),
            sender_name=sender_nick,
            reply_token="",
            local_files=local_files,
            bot_instance=self._dws_path,
            reply_to_msg_id=(group_quote(data) or group_quote(event)) if is_group or answer_intent(text) else "",
            sender_corp_id=str(data.get("corp_id") or data.get("sender_corp_id") or "") if is_group else "",
            platform_msg_id=msg_id,
            raw=event,
            is_direct=not is_group,
            chat_title=(data.get("conversation_title") or data.get("chat_title") or "") if is_group else "",
            attachment_loader=(dws_message_loader(self, msg_id, chat_id, text)
                               if deep_mode else None),
        )
        # Raw text, display names and CLI diagnostics may contain credentials.
        logger.info("DingTalk message received: text_chars=%d files=%d", len(text), len(local_files))

        # React on the original message: 收到 → 思考 → Done (state changes in place)
        self._react_status(chat_id, msg_id, "read")
        self._react_status(chat_id, msg_id, "thinking")

        from .reception_dispatcher import dispatch_reply
        def deliver(response):
            logger.info("[DONE] msg_id=%s reply_len=%d reply_files=%d", msg_id,
                        len(response.text or ""), len(response.file_paths))
            self._react_status(chat_id, msg_id, "done")
            self._send_reply(chat_id, sender_id, response, is_group, msg_id)
        try:
            return dispatch_reply(self.router, incoming, deliver)
        except Exception:
            if deep_mode and msg_id:
                # An admission/queue error must not make the in-memory cache
                # swallow a platform retry before durable recovery is possible.
                with self._seen_lock:
                    try:
                        self._seen_msg_ids.remove(msg_id)
                    except ValueError:
                        pass
            raise

    # --- Message sending ---

    _STATUS_EMOJI = {
        "read": "收到",        # RogerThat
        "thinking": "思考",    # Hmm…
        "working": "专注",     # Concentrate
        "done": "Done",
        "failed": "流汗",
    }
    _STATUS_PREV = {"thinking": "read", "working": "thinking", "done": "thinking", "failed": "thinking"}

    def _react_status(self, chat_id: str, msg_id: str, tag: str) -> None:
        """Add an emoji reaction on the original message; removes the previous
        status emoji so the state visibly changes in place (收到→思考→Done)."""
        emoji = self._STATUS_EMOJI.get(tag, "")
        if not emoji or not msg_id or not chat_id:
            return
        prev_tag = self._STATUS_PREV.get(tag)
        if prev_tag:
            prev_emoji = self._STATUS_EMOJI.get(prev_tag, "")
            if prev_emoji:
                args = [
                    "chat", "+messages-remove-emoji",
                    "--conversation-id", chat_id,
                    "--msg-id", msg_id,
                    "--emoji", prev_emoji,
                    "--yes", "-f", "json",
                ]
                self._dws_run(args, timeout=10)
        args = [
            "chat", "+messages-add-emoji",
            "--conversation-id", chat_id,
            "--msg-id", msg_id,
            "--emoji", emoji,
            "--yes", "-f", "json",
        ]
        rc, out, err = self._dws_run(args, timeout=10)
        if rc != 0:
            logger.warning("DWS status reaction failed")

    def _send_reply(
        self, chat_id: str, sender_id: str,
        response: OutgoingMessage, is_group: bool, msg_id: str = "",
    ) -> None:
        """Send reply via DWS chat message send."""
        def send(body):
            confirmed = self._send_text(chat_id, sender_id, body, is_group, msg_id)
            if confirmed is not True and getattr(response, "public_turn", None):
                response.public_turn = None
        deliver_reply(response, send,
                      lambda path: self._send_file(chat_id, sender_id, path, is_group),
                      **delivery_options(self.router))

    def _send_text(
        self, chat_id: str, sender_id: str,
        text: str, is_group: bool, msg_id: str = "",
    ) -> bool:
        """Send text message. Uses webhook robot if configured, else dws chat message send.

        Quote-reply (+messages-reply with @) requires user/bot identity, not webhook;
        re-enable via the IMBridge app bot once its version is approved.
        """
        robot_name = self.config.webhook_robot_name or "CyberSam"
        if robot_name not in text:
            text = f"[{robot_name}] {text}"

        if self.config.webhook_token and is_group:
            args = [
                "chat", "+messages-send",
                "--identity", "webhook",
                "--webhook-token", self.config.webhook_token,
                "--text", text,
                "--yes", "-f", "json",
            ]
            rc, out, err = self._dws_run(args, timeout=15)
            if rc != 0:
                logger.error('Webhook text send failed')
                raise RuntimeError("Webhook text send failed")
            else:
                logger.info("Webhook text sent successfully")
            return False

        args = ["chat", "message", "send", "--content", text, "--yes", "-f", "json"]
        if is_group and chat_id:
            args.extend(["--conversation-id", chat_id])
        elif sender_id:
            args.extend(["--open-dingtalk-id", sender_id])
        elif chat_id:
            args.extend(["--conversation-id", chat_id])
        else:
            raise RuntimeError("No recipient for DWS text send")

        rc, out, err = self._dws_run(args, timeout=15)
        if rc != 0:
            logger.error('DWS text send failed')
            raise RuntimeError("DWS text send failed")
        else:
            logger.info("DWS text sent successfully")
            logger.debug('DWS send result')
            if is_group and msg_id:
                from .reply_sender import ReplySender
                from .group_context import link
                receipt = ReplySender._dws_receipt(rc, out, {"chat_id": chat_id})
                if receipt.status == "sent":
                    link(self.router, self._dws_path, chat_id, msg_id, receipt.receipt["message_id"])
                    return True
            return False

    def _send_file(
        self, chat_id: str, sender_id: str,
        file_path: str, is_group: bool,
    ) -> None:
        """Send file via dws chat message send --msg-type file --file."""
        p = Path(file_path)
        target_args = []
        if is_group and chat_id:
            target_args = ["--conversation-id", chat_id]
        elif sender_id:
            target_args = ["--open-dingtalk-id", sender_id]
        elif chat_id:
            target_args = ["--conversation-id", chat_id]
        else:
            raise RuntimeError("No recipient for DWS file send")

        # Use --msg-type file --file <path> for all file types
        rc, out, err = self._dws_run(
            ["chat", "message", "send",
             "--msg-type", "file",
             "--file", file_path,
             "--yes", "-f", "json"]
            + target_args,
            timeout=60,
        )
        if rc == 0:
            logger.info("DWS file sent: %s", p.name)
        else:
            logger.error("DWS file send failed")
            raise RuntimeError("DWS file send failed")

    # --- DingTalk API fallback for file operations ---

    def _get_access_token(self) -> str:
        if self._access_token and time.time() < self._token_expires - 60:
            return self._access_token
        resp = httpx.post(
            f"{DINGTALK_BASE}/v1.0/oauth2/accessToken",
            json={"appKey": self.config.app_key, "appSecret": self.config.app_secret},
            timeout=10,
        )
        resp.raise_for_status()
        data = resp.json()
        self._access_token = data["accessToken"]
        self._token_expires = time.time() + data.get("expireIn", 7200)
        return self._access_token

    def _send_file_via_api(
        self, chat_id: str, sender_id: str,
        file_path: str, is_group: bool,
    ) -> None:
        try:
            download_code = self._upload_file(file_path)
            if not download_code:
                return
            p = Path(file_path)
            if is_group:
                open_conv_id = chat_id
                self._send_group_file(open_conv_id, download_code, p.name)
            else:
                self._send_single_file(sender_id, download_code, p.name)
        except Exception:
            logger.error('DingTalk file send (API) failed')

    def _upload_file(self, file_path: str) -> str | None:
        token = self._get_access_token()
        p = Path(file_path)
        is_image = p.suffix.lower() in (".png", ".jpg", ".jpeg", ".gif", ".bmp", ".webp")
        upload_type = "image" if is_image else "file"
        with open(file_path, "rb") as f:
            resp = httpx.post(
                f"{DINGTALK_BASE}/v1.0/robot/messageFiles/upload",
                headers={"x-acs-dingtalk-access-token": token},
                data={"robotCode": self.config.robot_code, "type": upload_type, "fileName": p.name},
                files={"file": (p.name, f)},
                timeout=60,
            )
        if resp.status_code != 200:
            logger.error('DingTalk upload failed')
            return None
        return resp.json().get("downloadCode")

    def _send_group_file(self, open_conv_id: str, download_code: str, file_name: str) -> None:
        token = self._get_access_token()
        p = Path(file_name)
        is_image = p.suffix.lower() in (".png", ".jpg", ".jpeg", ".gif", ".bmp", ".webp")
        msg_key = "sampleImage" if is_image else "sampleFile"
        resp = httpx.post(
            f"{DINGTALK_BASE}/v1.0/robot/groupMessages/send",
            headers={"x-acs-dingtalk-access-token": token},
            json={
                "msgParam": json.dumps({"downloadCode": download_code, "fileName": file_name}),
                "msgKey": msg_key,
                "openConversationId": open_conv_id,
                "robotCode": self.config.robot_code,
            },
            timeout=15,
        )
        if resp.status_code != 200:
            logger.error('DingTalk group file send failed')

    def _send_single_file(self, user_id: str, download_code: str, file_name: str) -> None:
        token = self._get_access_token()
        p = Path(file_name)
        is_image = p.suffix.lower() in (".png", ".jpg", ".jpeg", ".gif", ".bmp", ".webp")
        msg_key = "sampleImage" if is_image else "sampleFile"
        resp = httpx.post(
            f"{DINGTALK_BASE}/v1.0/robot/oToMessages/batchSend",
            headers={"x-acs-dingtalk-access-token": token},
            json={
                "robotCode": self.config.robot_code,
                "userIds": [user_id],
                "msgKey": msg_key,
                "msgParam": json.dumps({"downloadCode": download_code, "fileName": file_name}),
            },
            timeout=15,
        )
        if resp.status_code != 200:
            logger.error('DingTalk single file send failed')

    def _download_file(self, download_code: str, fallback_name: str) -> str | None:
        token = self._get_access_token()
        try:
            resp = httpx.get(
                f"{DINGTALK_BASE}/v1.0/robot/download/{download_code}",
                headers={"x-acs-dingtalk-access-token": token},
                timeout=60,
            )
            if resp.status_code == 200:
                path = self.file_dir / fallback_name
                path.write_bytes(resp.content)
                logger.info("Downloaded DingTalk file: %s", path)
                return str(path)
        except Exception:
            logger.error('DingTalk download failed')
        return None

    def _download_from_url(self, url: str, fallback_name: str) -> str | None:
        try:
            resp = httpx.get(url, timeout=60)
            if resp.status_code == 200:
                ext = ""
                if "." not in fallback_name:
                    ct = resp.headers.get("content-type", "")
                    ext = ".png" if "png" in ct else ".jpg" if "jpeg" in ct else ".bin"
                path = self.file_dir / f"{fallback_name}{ext}"
                path.write_bytes(resp.content)
                logger.info("Downloaded DingTalk file from URL: %s", path)
                return str(path)
        except Exception:
            logger.error('DingTalk URL download failed')
        return None

    def _download_media(self, media_id: str, msg_type: str) -> str | None:
        """Download media by mediaId. Uses API if credentials available."""
        # mediaId from flattened events starts with "@"
        mid = media_id.lstrip("@")
        if self.config.app_key and self.config.app_secret:
            # Use robot file download API
            return self._download_file(mid, f"media_{mid[:8]}")
        logger.info("Cannot download media %s: no app_key/app_secret configured", mid[:20])
        return None

    def stop(self) -> None:
        """Stop the bot."""
        self._stop.set()
        procs = getattr(self, "_consumer_procs", None) or []
        if procs:
            self._kill_consumers(procs)
        elif self._process:
            self._process.terminate()
