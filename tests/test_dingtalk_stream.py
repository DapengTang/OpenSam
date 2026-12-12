import asyncio
import json
import os
import tempfile
import unittest
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import Mock, patch

import httpx

from im_bridge.config_loader import Config, DingTalkConfig, load_config, validate_config, resolve_dingtalk_credentials
from im_bridge.dingtalk_stream_bot import DingTalkStreamBot
from im_bridge.message_router import OutgoingMessage
from im_bridge.sender import DingTalkSender, SendResult


class EnterpriseBotTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.config = DingTalkConfig(mode="stream", app_key="bot", app_secret="secret",
                                     robot_code="bot", only_reply_when_mentioned=True)
        self.router = Mock()
        self.router.process.return_value = OutgoingMessage(text="answer")
        self.bot = DingTalkStreamBot(self.config, self.router, self.tmp.name)
        self.addCleanup(self.bot._feedback.shutdown, wait=True)
        self.bot.sender = Mock(robot_code="bot")
        self.bot.sender.reply_to_group_message.return_value = SendResult(True)
        self.bot.sender.send_text_to_group.return_value = SendResult(True)
        self.bot.sender.send_text_to_user.return_value = SendResult(True)
        self.bot.sender.reply_to_direct_message.return_value = SendResult(True)

    def event(self, **values):
        return dict(robotCode="bot", conversationId="cid-group", msgId="message",
                    conversationType="2", senderStaffId="staff", isInAtList=True,
                    msgtype="text", text={"content": "hello"}, **values)

    def test_group_and_direct_reply_targets(self):
        event = self.event()
        self.bot._process(event)
        self.bot.sender.reply_to_group_message.assert_called_once_with("cid-group", "message", "answer")
        event.update(conversationType="1", isInAtList=False)
        self.bot._process(event)
        self.bot.sender.reply_to_direct_message.assert_called_once_with("staff", "hello", "answer")
        self.assertEqual(self.router.process.call_args.args[0].bot_instance, "bot")

    def test_allowlist_mentions_wrong_bot_and_duplicates(self):
        self.config.allow_group_only = True
        self.config.allowed_groups = [{"conversation_id": "cid-group"}]
        original = self.event()
        for field, value in (("robotCode", "other"), ("conversationId", "other"),
                             ("isInAtList", False), ("conversationType", "1")):
            event = dict(original, **{field: value})
            self.assertTrue(self.bot.accept(event))
            self.assertTrue(self.bot._pending.empty())
        self.assertTrue(self.bot.accept(original))
        self.assertTrue(self.bot.accept(original))
        self.assertEqual(self.bot._pending.qsize(), 1)

    def test_overload_can_be_redelivered(self):
        import queue
        self.bot._pending = queue.Queue(maxsize=1)
        self.bot.accept(self.event())
        event = dict(self.event(), msgId="second")
        self.assertFalse(self.bot.accept(event))
        self.bot._pending.get_nowait()
        self.assertTrue(self.bot.accept(event))

    def test_direct_allowlist_uses_corp_and_staff_id_without_opening_groups(self):
        self.config.allow_group_only = True
        self.config.allowed_groups = [{"conversation_id": "cid-group"}]
        self.config.allowed_direct_users = [{"corp_id": "corp", "user_id": "owner"}]
        direct = dict(self.event(), conversationType="1", conversationId="dm",
                      senderStaffId="owner", senderCorpId="corp", isInAtList=False)
        for changes in ({"senderStaffId": "other", "senderNick": "示例用户"},
                        {"senderCorpId": "other"}, {"senderStaffId": ""},
                        {"senderCorpId": None}, {"conversationType": "unknown"},
                        {"conversationType": "2", "conversationId": "other-group", "isInAtList": True}):
            self.bot.accept(dict(direct, **changes))
            self.assertTrue(self.bot._pending.empty())
        self.bot.accept(direct)
        queued = self.bot._pending.get_nowait()
        self.bot._process(*queued)
        self.bot.sender.reply_to_direct_message.assert_called_once_with("owner", "hello", "answer")
        self.assertTrue(self.router.process.call_args.args[0].is_direct)
        self.bot.accept(dict(self.event(), msgId="allowed-group"))
        self.assertEqual(self.bot._pending.qsize(), 1)

    def test_picture_and_rich_text(self):
        with patch.object(self.bot, "_download", return_value="/tmp/image.png") as download:
            event = dict(self.event(), msgtype="picture", text={},
                         content={"downloadCode": "code", "fileName": "pic.png"})
            self.bot._process(event)
            download.assert_called_once_with("code", "pic.png")
            self.assertEqual(self.router.process.call_args.args[0].local_files, ["/tmp/image.png"])
            event.update(msgtype="richText", content={"richText": [
                {"text": "describe"}, {"downloadCode": "picture"}]})
            self.bot._process(event)
            self.assertEqual(self.router.process.call_args.args[0].text, "describe")

    def test_sdk_callback_acks_without_waiting_for_agent(self):
        import dingtalk_stream
        with patch.object(dingtalk_stream, "DingTalkStreamClient") as cls, \
             patch("im_bridge.dingtalk_stream_bot.threading.Thread"):
            self.bot.start()
        topic, handler = cls.return_value.register_callback_handler.call_args.args
        self.assertEqual(topic, dingtalk_stream.ChatbotMessage.TOPIC)
        result = asyncio.run(handler.process(SimpleNamespace(data=self.event())))
        self.assertEqual(result[0], dingtalk_stream.AckMessage.STATUS_OK)
        self.router.process.assert_not_called()

    def test_stream_sends_as_robot_without_dws_or_webhook(self):
        self.config.webhook_token = "old-webhook"
        sender = DingTalkSender(Config(dingtalk=self.config))
        with patch.object(sender, "_dws_run") as dws, \
             patch.object(sender, "_headers", return_value={}), \
             patch("im_bridge.sender.httpx.post", return_value=httpx.Response(200, json={})) as post:
            self.assertTrue(sender.send_text_to_group("cid", "hello").success)
            self.assertTrue(sender.send_text_to_user("staff", "hello").success)
            dws.assert_not_called()
            body = post.call_args.kwargs["json"]
            self.assertEqual(body["robotCode"], "bot")
            self.assertEqual(body["userIds"], ["staff"])

    def test_direct_markdown_quotes_original_and_preserves_answer(self):
        sender = DingTalkSender(Config(dingtalk=self.config))
        with patch.object(sender, "_headers", return_value={}), \
             patch("im_bridge.sender.httpx.post", return_value=httpx.Response(200, json={})) as post:
            self.assertTrue(sender.reply_to_direct_message("owner", "第一行\n第二行", "**答案**").success)
            body = post.call_args.kwargs["json"]
            self.assertEqual(body["msgKey"], "sampleMarkdown")
            self.assertEqual(body["userIds"], ["owner"])
            self.assertEqual(json.loads(body["msgParam"])["text"], "> 第一行\n> 第二行\n\n**答案**")

    def test_direct_status_replaces_received_thinking_and_done(self):
        event = dict(self.event(), conversationType="1")
        for state in ["received", "thinking", "done"]:
            self.bot._set_status(event, state)
        calls = self.bot.sender.react_to_message.call_args_list
        self.assertEqual([c.args[2] for c in calls], ["收到", "思考", "收到", "Done", "思考"])
        self.assertTrue(calls[2].kwargs["recall"])
        self.assertTrue(calls[4].kwargs["recall"])
        self.assertEqual(self.bot._reactions, {})

    def test_file_upload_and_invalid_recipient(self):
        path = Path(self.tmp.name) / "report.pdf"
        path.write_bytes(b"test")
        sender = DingTalkSender(Config(dingtalk=self.config))
        with patch.object(sender, "_get_access_token", return_value="token"), \
             patch("im_bridge.sender.httpx.post", side_effect=[
                 httpx.Response(200, json={"media_id": "media"}),
                 httpx.Response(200, json={"invalidStaffIdList": ["staff"]})]) as post:
            self.assertFalse(sender.send_file_to_user("staff", str(path)).success)
            self.assertIn("media", post.call_args_list[0].kwargs["files"])
            body = post.call_args.kwargs["json"]
            self.assertEqual(json.loads(body["msgParam"])["mediaId"], "media")
            self.assertEqual(body["msgKey"], "sampleFile")

    def test_credentials_from_environment_and_mode_validation(self):
        path = Path(self.tmp.name) / "config.yaml"
        path.write_text('dingtalk:\n  mode: stream\nfeishu:\n  enabled: false\n')
        with patch.dict(os.environ, {"DINGTALK_CLIENT_ID": "bot", "DINGTALK_CLIENT_SECRET": "secret"}):
            config = load_config(str(path))
        self.assertEqual(config.dingtalk.robot_code, "bot")
        self.assertEqual(validate_config(config), [])
        config.dingtalk.mode = "typo"
        self.assertTrue(validate_config(config))

    def test_image_uses_official_template(self):
        self.assertEqual(DingTalkSender._detect_msg_key("photo.png"), "sampleImageMsg")
        self.assertEqual(DingTalkSender._file_params("photo.png", "media"), {"photoURL": "media"})

    def test_main_selects_stream_implementation(self):
        from im_bridge.main import start_dingtalk
        with patch("im_bridge.dingtalk_stream_bot.DingTalkStreamBot") as cls, \
             patch("im_bridge.main.threading.Thread"):
            start_dingtalk(Config(dingtalk=self.config), self.router)
        cls.assert_called_once()

    def test_startup_credentials_stay_in_memory(self):
        config = DingTalkConfig(mode="stream", unified_app_id="app")
        result = SimpleNamespace(returncode=0, stdout=json.dumps({"ok": True, "data": {
            "clientId": "bot", "clientSecret": "private-value"}}))
        with patch("im_bridge.config_loader.subprocess.run", return_value=result) as run:
            resolve_dingtalk_credentials(config)
        self.assertEqual(config.app_secret, "private-value")
        self.assertNotIn("private-value", str(run.call_args))

    def test_credentials_fail_closed_for_wrong_app(self):
        config = DingTalkConfig(mode="stream", unified_app_id="app", app_key="expected")
        result = SimpleNamespace(returncode=0, stdout=json.dumps({"ok": True, "data": {
            "clientId": "other", "clientSecret": "private-value"}}))
        with patch("im_bridge.config_loader.subprocess.run", return_value=result):
            with self.assertRaises(ValueError) as error:
                resolve_dingtalk_credentials(config)
        self.assertNotIn("private-value", str(error.exception))
        self.assertEqual(config.app_secret, "")

    def test_status_replaces_previous_reaction_as_robot(self):
        event = self.event()
        for state in ("received", "thinking", "done"):
            self.bot._set_status(event, state)
        calls = self.bot.sender.react_to_message.call_args_list
        self.assertEqual([c.args[2] for c in calls], [
            "收到", "思考", "收到", "Done", "思考"])
        self.assertEqual([c.kwargs.get("recall", False) for c in calls], [False, False, True, False, True])

    def test_send_failure_never_marks_done(self):
        event = self.event()
        self.bot.sender.reply_to_group_message.return_value = SendResult(False)
        with patch.object(self.bot._feedback, "submit") as submit:
            self.bot._process_queued(event)
        self.assertEqual([c.args[2] for c in submit.call_args_list], ["thinking", "failed"])

    def test_reaction_failure_does_not_block_answer(self):
        self.bot.sender.react_to_message.side_effect = RuntimeError("network")
        self.bot._set_status(self.event(), "received")
        self.bot._process(self.event())
        self.bot.sender.reply_to_group_message.assert_called_once()

    def test_quote_resolves_author_and_uses_bot_identity(self):
        sender = DingTalkSender(Config(dingtalk=self.config))
        resolved = json.dumps({"messages": [{"messageId": "msg", "conversationId": "cid",
                                           "senderId": "open-author"}]})
        sent = json.dumps({"success": True, "result": {"processQueryKey": "task"}})
        with patch.object(sender, "_dws_run", side_effect=[(0, resolved, ""), (0, sent, "")]) as run:
            self.assertTrue(sender.reply_to_group_message("cid", "msg", "answer").success)
        args = run.call_args.args[0]
        self.assertIn("send-by-bot", args)
        self.assertEqual(args[args.index("--robot-code")+1], "bot")
        self.assertEqual(args[args.index("--reply")+1], "msg")
        self.assertEqual(args[args.index("--ref-sender")+1], "open-author")

    def test_quote_cannot_resolve_different_group(self):
        sender = DingTalkSender(Config(dingtalk=self.config))
        resolved = json.dumps({"messages": [{"messageId": "msg", "conversationId": "other",
                                           "senderId": "author"}]})
        with patch.object(sender, "_dws_run", return_value=(0, resolved, "")) as run:
            self.assertFalse(sender.reply_to_group_message("cid", "msg", "answer").success)
            run.assert_called_once()

    def test_reaction_api_checks_business_success(self):
        sender = DingTalkSender(Config(dingtalk=self.config))
        with patch.object(sender, "_headers", return_value={}), \
             patch("im_bridge.sender.httpx.post", return_value=httpx.Response(200, json={"success": False})) as post:
            self.assertFalse(sender.react_to_message("cid", "msg", "Done"))
        self.assertEqual(post.call_args.kwargs["json"]["robotCode"], "bot")


if __name__ == "__main__":
    unittest.main()
