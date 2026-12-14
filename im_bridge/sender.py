"""IM Sender - send files and messages directly to DingTalk/Feishu contacts.

This is the "reverse" channel: instead of waiting for IM messages to arrive,
this module proactively sends files/text to specific people or groups.
Designed to be called by Codex/Trae via the HTTP API or CLI.
"""

from __future__ import annotations

import json
import logging
import subprocess
import time
from dataclasses import dataclass, field
from pathlib import Path
from typing import Optional

import httpx

from .config_loader import Config, Contact, resolve_contact

try:
    import lark_oapi as lark
    from lark_oapi.api.im.v1 import (
        CreateFileRequest,
        CreateFileRequestBody,
        CreateImageRequest,
        CreateImageRequestBody,
        CreateMessageRequest,
        CreateMessageRequestBody,
    )
    HAS_LARK_SDK = True
except ImportError:
    lark = None
    HAS_LARK_SDK = False

logger = logging.getLogger(__name__)

DINGTALK_BASE = "https://api.dingtalk.com"


@dataclass
class SendResult:
    success: bool
    message: str = ""
    detail: str = ""
    remote_id: str = ""


class DingTalkSender:
    """Sends messages and files to DingTalk users and groups.

    In DWS mode, text is sent via `dws chat message send`.
    File operations fall back to DingTalk API (needs app_key/app_secret).
    In stream mode, all operations use the DingTalk API.
    """

    def __init__(self, config: Config):
        self.config = config
        self.robot_code = config.dingtalk.robot_code or config.dingtalk.app_key
        self._dws_path = config.dingtalk.dws_path or "dws"
        self._profile = config.dingtalk.profile or ""
        self._use_dws = config.dingtalk.mode == "dws"
        self._access_token: str | None = None
        self._token_expires: float = 0.0

    def _dws_run(self, args: list[str], timeout: int = 15) -> tuple[int, str, str]:
        cmd = [self._dws_path]
        if self._profile:
            cmd.extend(["--profile", self._profile])
        cmd.extend(args)
        try:
            result = subprocess.run(cmd, capture_output=True, text=True, timeout=timeout)
            return result.returncode, result.stdout.strip(), result.stderr.strip()
        except FileNotFoundError:
            return 1, "", "dws not found"
        except subprocess.TimeoutExpired:
            return 1, "", "timeout"

    def _get_access_token(self) -> str:
        if self._access_token and time.time() < self._token_expires - 60:
            return self._access_token
        resp = httpx.post(
            f"{DINGTALK_BASE}/v1.0/oauth2/accessToken",
            json={"appKey": self.config.dingtalk.app_key,
                  "appSecret": self.config.dingtalk.app_secret},
            timeout=10,
        )
        resp.raise_for_status()
        data = resp.json()
        self._access_token = data["accessToken"]
        self._token_expires = time.time() + data.get("expireIn", 7200)
        return self._access_token

    def _headers(self) -> dict:
        return {"x-acs-dingtalk-access-token": self._get_access_token()}

    def react_to_message(self, chat_id: str, message_id: str, emoji: str,
                         recall: bool = False) -> bool:
        """Use the app robot identity, never the personal-account reaction API."""
        action = "recall" if recall else "reply"
        resp = httpx.post(
            f"{DINGTALK_BASE}/v1.0/robot/emotion/{action}",
            headers=self._headers(),
            json={"robotCode": self.robot_code, "openConversationId": chat_id,
                  "openMsgId": message_id, "emotionType": 1, "emotionName": emoji},
            timeout=5,
        )
        return resp.status_code == 200 and resp.json().get("success") is True

    def reply_to_group_message(self, chat_id: str, message_id: str, text: str) -> SendResult:
        """Resolve the original author and send a native quote as the configured bot."""
        rc, out, _ = self._dws_run([
            "chat", "+messages-mget", "--msg-ids", message_id,
            "--no-reactions", "--no-threads", "--format", "json",
        ])
        try:
            data = json.loads(out)
            matches = [m for m in data.get("messages", [])
                       if m.get("messageId") == message_id and m.get("conversationId") == chat_id]
            if rc or len(matches) != 1 or not matches[0].get("senderId"):
                return SendResult(False, "Cannot resolve quoted message author")
            author = matches[0]["senderId"]
        except (ValueError, TypeError, AttributeError):
            return SendResult(False, "Cannot resolve quoted message author")
        rc, out, _ = self._dws_run([
            "chat", "message", "send-by-bot", "--robot-code", self.robot_code,
            "--conversation-id", chat_id, "--reply", message_id, "--ref-sender", author,
            "--title", "回复", "--text", text, "--yes", "--format", "json",
        ], timeout=30)
        try:
            result = json.loads(out)
            success = (not rc and result.get("success") is True
                       and bool((result.get("result") or {}).get("processQueryKey")))
        except (ValueError, TypeError, AttributeError):
            success = False
        payload = result["result"] if success else {}
        remote = payload.get("openMessageId") or payload.get("messageId") or payload.get("msgId")
        room = payload.get("openConversationId") or payload.get("conversationId")
        valid = isinstance(remote, str) and 0 < len(remote) <= 256 and (not room or room == chat_id)
        return SendResult(success, "Bot quote submitted" if success else "Bot quote send failed",
                          remote_id=remote if valid else "")

    def reply_to_direct_message(self, user_id: str, original_text: str, text: str) -> SendResult:
        """Bot DM API has no native quote: render the original question in a Markdown blockquote."""
        import html
        # Escape user text to prevent link/image markup in the quoted question.
        original = html.escape(original_text or "[消息]", quote=False)
        for char in ("\\", "`", "*", "_", "[", "]", "(", ")", "!", "#"):
            original = original.replace(char, "\\" + char)
        quote = "\n".join("> " + line for line in original.splitlines())
        resp = httpx.post(
            f"{DINGTALK_BASE}/v1.0/robot/oToMessages/batchSend",
            headers=self._headers(),
            json={"robotCode": self.robot_code, "userIds": [user_id],
                  "msgKey": "sampleMarkdown",
                  "msgParam": json.dumps({"title": "回复", "text": f"{quote}\n\n{text}"})},
            timeout=15,
        )
        return SendResult(self._send_succeeded(resp), "Bot direct reply submitted")

    def send_text_to_user(self, user_id: str, text: str) -> SendResult:
        if self._use_dws:
            rc, out, err = self._dws_run([
                "chat", "message", "send", "--user-id", user_id,
                "--text", text, "--yes", "-f", "json",
            ])
            if rc == 0:
                return SendResult(success=True, message=f"Text sent to DingTalk user {user_id}")
            logger.error("DWS text send to user failed: %s", err or out)
            # Fall through to API if app_key is available
            if not self.config.dingtalk.app_key:
                return SendResult(success=False, message="Send failed", detail=err or out)
        resp = httpx.post(
            f"{DINGTALK_BASE}/v1.0/robot/oToMessages/batchSend",
            headers=self._headers(),
            json={
                "robotCode": self.robot_code,
                "userIds": [user_id],
                "msgKey": "sampleText",
                "msgParam": json.dumps({"content": text}),
            },
            timeout=15,
        )
        if self._send_succeeded(resp):
            return SendResult(success=True, message=f"Text sent to DingTalk user {user_id}")
        return SendResult(success=False, message="Send failed", detail=resp.text)

    def send_text_to_group(self, open_conversation_id: str, text: str) -> SendResult:
        if self._use_dws:
            rc, out, err = self._dws_run([
                "chat", "message", "send", "--chat-id", open_conversation_id,
                "--text", text, "--yes", "-f", "json",
            ])
            if rc == 0:
                return SendResult(success=True, message=f"Text sent to DingTalk group {open_conversation_id}")
            logger.error("DWS text send to group failed: %s", err or out)
            if not self.config.dingtalk.app_key:
                return SendResult(success=False, message="Send failed", detail=err or out)
        resp = httpx.post(
            f"{DINGTALK_BASE}/v1.0/robot/groupMessages/send",
            headers=self._headers(),
            json={
                "msgParam": json.dumps({"content": text}),
                "msgKey": "sampleText",
                "openConversationId": open_conversation_id,
                "robotCode": self.robot_code,
            },
            timeout=15,
        )
        if self._send_succeeded(resp):
            return SendResult(success=True, message=f"Text sent to DingTalk group {open_conversation_id}")
        return SendResult(success=False, message="Send failed", detail=resp.text)

    def send_file_to_user(self, user_id: str, file_path: str) -> SendResult:
        download_code = self._upload_file(file_path)
        if not download_code:
            return SendResult(success=False, message="File upload failed")
        file_name = Path(file_path).name
        msg_key = self._detect_msg_key(file_path)
        resp = httpx.post(
            f"{DINGTALK_BASE}/v1.0/robot/oToMessages/batchSend",
            headers=self._headers(),
            json={
                "robotCode": self.robot_code,
                "userIds": [user_id],
                "msgKey": msg_key,
                "msgParam": json.dumps(self._file_params(file_path, download_code)),
            },
            timeout=15,
        )
        if self._send_succeeded(resp):
            return SendResult(success=True, message=f"File '{file_name}' sent to DingTalk user {user_id}")
        return SendResult(success=False, message="Send failed", detail=resp.text)

    def send_file_to_group(self, open_conversation_id: str, file_path: str) -> SendResult:
        download_code = self._upload_file(file_path)
        if not download_code:
            return SendResult(success=False, message="File upload failed")
        file_name = Path(file_path).name
        msg_key = self._detect_msg_key(file_path)
        resp = httpx.post(
            f"{DINGTALK_BASE}/v1.0/robot/groupMessages/send",
            headers=self._headers(),
            json={
                "msgParam": json.dumps(self._file_params(file_path, download_code)),
                "msgKey": msg_key,
                "openConversationId": open_conversation_id,
                "robotCode": self.robot_code,
            },
            timeout=15,
        )
        if self._send_succeeded(resp):
            return SendResult(success=True, message=f"File '{file_name}' sent to DingTalk group {open_conversation_id}")
        return SendResult(success=False, message="Send failed", detail=resp.text)

    def _upload_file(self, file_path: str) -> str | None:
        p = Path(file_path)
        is_image = p.suffix.lower() in (".png", ".jpg", ".jpeg", ".gif", ".bmp", ".webp")
        upload_type = "image" if is_image else "file"
        with open(file_path, "rb") as f:
            resp = httpx.post(
                "https://oapi.dingtalk.com/media/upload",
                params={"access_token": self._get_access_token()},
                headers=self._headers(),
                data={"type": upload_type},
                files={"media": (p.name, f)},
                timeout=60,
            )
        if resp.status_code != 200:
            logger.error("DingTalk upload failed (%d): %s", resp.status_code, resp.text)
            return None
        return resp.json().get("media_id")

    @staticmethod
    def _send_succeeded(resp) -> bool:
        if resp.status_code != 200:
            return False
        data = resp.json()
        return (data.get("errcode", 0) == 0 and not data.get("code")
                and not data.get("invalidStaffIdList")
                and not data.get("flowControlledStaffIdList"))

    @staticmethod
    def _file_params(file_path: str, media_id: str) -> dict:
        p = Path(file_path)
        if DingTalkSender._detect_msg_key(file_path) == "sampleImageMsg":
            return {"photoURL": media_id}
        return {"mediaId": media_id, "fileName": p.name,
                "fileType": p.suffix.lstrip(".")}

    @staticmethod
    def _detect_msg_key(file_path: str) -> str:
        ext = Path(file_path).suffix.lower()
        if ext in (".png", ".jpg", ".jpeg", ".gif", ".bmp", ".webp"):
            return "sampleImageMsg"
        return "sampleFile"


class FeishuSender:
    """Sends messages and files to Feishu users and groups.

    In cli mode, uses lark-cli im +messages-send for text and file sending.
    In sdk mode, uses lark-oapi SDK (needs app_id/app_secret).
    """

    def __init__(self, config: Config):
        self.config = config
        self._cli_path = config.feishu.cli_path or "lark-cli"
        self._profile = config.feishu.profile or ""
        self._use_cli = config.feishu.mode == "cli"
        self._client = None
        if not self._use_cli:
            if not HAS_LARK_SDK:
                raise ImportError(
                    "lark-oapi not installed. Install: pip install lark-oapi>=1.3.0 "
                    "or switch feishu.mode to 'cli'"
                )
            self._client = (
                lark.Client.builder()
                .app_id(config.feishu.app_id)
                .app_secret(config.feishu.app_secret)
                .build()
            )

    def _cli_base_args(self) -> list[str]:
        args = [self._cli_path]
        if self._profile:
            args.extend(["--profile", self._profile])
        return args

    def _cli_run(self, args: list[str], timeout: int = 15) -> tuple[int, str, str]:
        cmd = self._cli_base_args() + args
        try:
            result = subprocess.run(cmd, capture_output=True, text=True, timeout=timeout)
            return result.returncode, result.stdout.strip(), result.stderr.strip()
        except FileNotFoundError:
            return 1, "", "lark-cli not found"
        except subprocess.TimeoutExpired:
            return 1, "", "timeout"

    def send_text_to_user(self, open_id: str, text: str) -> SendResult:
        if self._use_cli:
            rc, out, err = self._cli_run([
                "im", "+messages-send", "--user-id", open_id,
                "--text", text, "--format", "json",
            ])
            if rc == 0:
                return SendResult(success=True, message=f"Text sent to Feishu user {open_id}")
            logger.error("lark-cli text send to user failed: %s", err or out)
            return SendResult(success=False, message="Send failed", detail=err or out)
        return self._send_message(open_id, "open_id", "text", json.dumps({"text": text}))

    def send_text_to_group(self, chat_id: str, text: str) -> SendResult:
        if self._use_cli:
            rc, out, err = self._cli_run([
                "im", "+messages-send", "--chat-id", chat_id,
                "--text", text, "--format", "json",
            ])
            if rc == 0:
                return SendResult(success=True, message=f"Text sent to Feishu group {chat_id}")
            logger.error("lark-cli text send to group failed: %s", err or out)
            return SendResult(success=False, message="Send failed", detail=err or out)
        return self._send_message(chat_id, "chat_id", "text", json.dumps({"text": text}))

    def send_file_to_user(self, open_id: str, file_path: str) -> SendResult:
        if self._use_cli:
            p = Path(file_path)
            is_image = p.suffix.lower() in (".png", ".jpg", ".jpeg", ".gif", ".bmp", ".webp")
            flag = "--image" if is_image else "--file"
            rc, out, err = self._cli_run([
                "im", "+messages-send", "--user-id", open_id,
                flag, file_path, "--format", "json",
            ], timeout=30)
            if rc == 0:
                return SendResult(success=True, message=f"File '{p.name}' sent to Feishu user {open_id}")
            logger.error("lark-cli file send to user failed: %s", err or out)
            return SendResult(success=False, message="Send failed", detail=err or out)
        return self._send_file(open_id, "open_id", file_path)

    def send_file_to_group(self, chat_id: str, file_path: str) -> SendResult:
        if self._use_cli:
            p = Path(file_path)
            is_image = p.suffix.lower() in (".png", ".jpg", ".jpeg", ".gif", ".bmp", ".webp")
            flag = "--image" if is_image else "--file"
            rc, out, err = self._cli_run([
                "im", "+messages-send", "--chat-id", chat_id,
                flag, file_path, "--format", "json",
            ], timeout=30)
            if rc == 0:
                return SendResult(success=True, message=f"File '{p.name}' sent to Feishu group {chat_id}")
            logger.error("lark-cli file send to group failed: %s", err or out)
            return SendResult(success=False, message="Send failed", detail=err or out)
        return self._send_file(chat_id, "chat_id", file_path)

    def _send_file(self, receive_id: str, receive_id_type: str, file_path: str) -> SendResult:
        p = Path(file_path)
        is_image = p.suffix.lower() in (".png", ".jpg", ".jpeg", ".gif", ".bmp", ".webp")
        try:
            if is_image:
                file_key = self._upload_image(file_path)
                if not file_key:
                    return SendResult(success=False, message="Image upload failed")
                return self._send_message(receive_id, receive_id_type, "image",
                                          json.dumps({"image_key": file_key}))
            else:
                file_key = self._upload_file(file_path)
                if not file_key:
                    return SendResult(success=False, message="File upload failed")
                return self._send_message(receive_id, receive_id_type, "file",
                                          json.dumps({"file_key": file_key, "file_name": p.name}))
        except Exception as e:
            return SendResult(success=False, message="Send failed", detail=str(e))

    def _upload_image(self, file_path: str) -> str:
        with open(file_path, "rb") as f:
            req = (
                CreateImageRequest.builder()
                .request_body(
                    CreateImageRequestBody.builder()
                    .image_type("message")
                    .image(f)
                    .build()
                )
                .build()
            )
            resp = self._client.im.v1.image.create(req)
            if resp.success() and resp.data:
                return resp.data.image_key
            logger.error("Feishu image upload failed: %s %s", resp.code, resp.msg)
        return ""

    def _upload_file(self, file_path: str) -> str:
        p = Path(file_path)
        with open(file_path, "rb") as f:
            req = (
                CreateFileRequest.builder()
                .request_body(
                    CreateFileRequestBody.builder()
                    .file_type("stream")
                    .file_name(p.name)
                    .file(f)
                    .build()
                )
                .build()
            )
            resp = self._client.im.v1.file.create(req)
            if resp.success() and resp.data:
                return resp.data.file_key
            logger.error("Feishu file upload failed: %s %s", resp.code, resp.msg)
        return ""

    def _send_message(self, receive_id: str, receive_id_type: str,
                      msg_type: str, content: str) -> SendResult:
        req = (
            CreateMessageRequest.builder()
            .receive_id_type(receive_id_type)
            .request_body(
                CreateMessageRequestBody.builder()
                .receive_id(receive_id)
                .msg_type(msg_type)
                .content(content)
                .build()
            )
            .build()
        )
        resp = self._client.im.v1.message.create(req)
        if resp.success():
            return SendResult(success=True,
                              message=f"{msg_type} sent to Feishu {receive_id_type} {receive_id}")
        return SendResult(success=False, message="Send failed",
                          detail=f"{resp.code}: {resp.msg}")


class IMSender:
    """Unified sender - routes to DingTalk or Feishu based on platform."""

    def __init__(self, config: Config):
        self.config = config
        self._dingtalk: DingTalkSender | None = None
        self._feishu: FeishuSender | None = None

    @property
    def dingtalk(self) -> DingTalkSender:
        if self._dingtalk is None:
            self._dingtalk = DingTalkSender(self.config)
        return self._dingtalk

    @property
    def feishu(self) -> FeishuSender:
        if self._feishu is None:
            self._feishu = FeishuSender(self.config)
        return self._feishu

    def send(
        self,
        platform: str,
        target: str,
        text: str = "",
        file_path: str = "",
        is_group: bool = False,
    ) -> SendResult:
        """Send a message or file to a contact on the specified platform.

        Args:
            platform: "dingtalk" or "feishu"
            target: alias, name, or ID of the contact/group
            text: text message to send (can be empty if only sending file)
            file_path: path to file to send (can be empty if only sending text)
            is_group: whether target is a group chat

        Returns:
            SendResult with success status and details.
        """
        if platform not in ("dingtalk", "feishu"):
            return SendResult(success=False, message=f"Unknown platform: {platform}")

        contact = resolve_contact(self.config, platform, target, is_group)
        if not contact:
            return SendResult(success=False,
                              message=f"Could not resolve target '{target}' on {platform}")

        sender = self.dingtalk if platform == "dingtalk" else self.feishu

        results: list[SendResult] = []

        if file_path:
            if not Path(file_path).exists():
                return SendResult(success=False, message=f"File not found: {file_path}")

            if is_group:
                if platform == "dingtalk":
                    r = sender.send_file_to_group(contact.open_conversation_id, file_path)
                else:
                    r = sender.send_file_to_group(contact.chat_id, file_path)
            else:
                if platform == "dingtalk":
                    r = sender.send_file_to_user(contact.user_id, file_path)
                else:
                    r = sender.send_file_to_user(contact.open_id, file_path)
            results.append(r)

        if text:
            if is_group:
                if platform == "dingtalk":
                    r = sender.send_text_to_group(contact.open_conversation_id, text)
                else:
                    r = sender.send_text_to_group(contact.chat_id, text)
            else:
                if platform == "dingtalk":
                    r = sender.send_text_to_user(contact.user_id, text)
                else:
                    r = sender.send_text_to_user(contact.open_id, text)
            results.append(r)

        if not results:
            return SendResult(success=False, message="Nothing to send (no text or file)")

        all_ok = all(r.success for r in results)
        msgs = [r.message for r in results]
        return SendResult(
            success=all_ok,
            message="; ".join(msgs),
            detail="; ".join(r.detail for r in results if r.detail),
        )

    def list_contacts(self) -> dict:
        """Return all configured contacts for display."""
        def _serialize(contacts: list[Contact]) -> list[dict]:
            return [
                {
                    "alias": c.alias,
                    "name": c.name,
                    "user_id": c.user_id,
                    "open_id": c.open_id,
                    "email": c.email,
                    "chat_id": c.chat_id,
                    "open_conversation_id": c.open_conversation_id,
                }
                for c in contacts
            ]
        return {
            "dingtalk": _serialize(self.config.contacts.dingtalk),
            "feishu": _serialize(self.config.contacts.feishu),
            "dingtalk_groups": _serialize(self.config.contacts.dingtalk_groups),
            "feishu_groups": _serialize(self.config.contacts.feishu_groups),
        }
