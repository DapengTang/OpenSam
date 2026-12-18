import json
import tempfile
import unittest
from pathlib import Path

from unittest.mock import Mock, patch

from im_bridge.agent_base import AgentResult
from im_bridge.config_loader import Config, SessionConfig
from im_bridge.feishu_bot import FeishuBot
from im_bridge.message_router import MessageRouter


def event(**fields):
    return {"type": "im.message.receive_v1", "chat_type": "p2p", "chat_id": "oc_test",
            "sender_id": "ou_owner", "sender_type": "user", "message_id": "om_request",
            "message_type": "text", "content": "你好", **fields}


class FeishuMediaTests(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.root = Path(tmp.name)
        self.config = Config(session=SessionConfig(enabled=False, db_path=str(self.root / "session.db")))
        self.config.feishu.private_only = True
        self.config.feishu.owner_open_id = "ou_owner"
        self.config.feishu.send_as = "bot"
        self.agent = Mock()
        self.agent.name = "fixture"
        self.agent.execute.return_value = AgentResult(True, text="已收到")
        self.router = MessageRouter(self.config, self.agent)
        self.bot = FeishuBot(self.config.feishu, self.router, str(self.root / "attachments"))
        self.calls = []

        def command(args, **kwargs):
            self.calls.append((args, kwargs))
            if "--image" in args or "--file" in args:
                file = args[args.index("--image" if "--image" in args else "--file") + 1]
                self.assertTrue(file.startswith("./"))
                self.assertTrue((Path(kwargs["cwd"]) / file).is_file())
            return 0, '{"ok":true,"data":{"chat_id":"oc_test","message_id":"om_out"}}', ""

        self.bot._cli_run = Mock(side_effect=command)

    def meta(self, kind, body, message="om_request", sender="ou_owner"):
        return 0, json.dumps({"ok": True, "data": {"items": [{"message_id": message, "chat_id": "oc_test",
            "msg_type": kind, "body": {"content": json.dumps(body)},
            "sender": {"id": sender, "sender_type": "user"}}]}}), ""

    def test_plain_text_v100_routes_and_replies_once(self):
        self.bot._handle_event(event())
        self.bot._handle_event(event(event_id="second"))
        args, extra = self.calls[0]
        self.assertEqual(args[:2], ["im", "+messages-reply"])
        self.assertIn("--idempotency-key", args)
        self.assertEqual(extra["input_text"], "已收到")
        self.assertEqual(len(self.calls), 1)
        self.agent.execute.assert_called_once()

    def test_group_lookup_provides_a_cached_read_only_name(self):
        self.config.feishu.private_only = False
        self.config.feishu.only_reply_when_mentioned = False
        self.bot._cli_run.side_effect = None
        self.bot._cli_run.return_value = (0, '{"ok":true,"data":{"name":"产品讨论群"}}', "")
        with patch("im_bridge.reception_dispatcher.dispatch_reply") as dispatch:
            self.bot._handle_event(event(chat_type="group"))
            self.bot._handle_event(event(chat_type="group", message_id="om_next"))
        for call in dispatch.call_args_list:
            self.assertEqual(call.args[1].chat_title, "产品讨论群")
        self.assertEqual(dispatch.call_count, 2)
        self.bot._cli_run.assert_called_once_with(
            ["im", "chats", "get", "--chat-id", "oc_test", "--as", "bot"], timeout=3)

    def test_non_owner_group_and_bot_do_not_read_attachment(self):
        self.config.feishu.acknowledge_reaction = True
        with patch("im_bridge.feishu_bot.bounded_cli_read") as read:
            self.bot._handle_event(event(sender_id="ou_other", message_type="image"))
            self.bot._handle_event(event(chat_type="group", message_type="file"))
            self.bot._handle_event(event(sender_type="bot", message_type="post"))
        read.assert_not_called()
        self.agent.execute.assert_not_called()
        self.assertEqual(self.calls, [])

    def test_reaction_uses_bot_identity_and_precedes_media_processing(self):
        self.config.feishu.acknowledge_reaction = True
        self.config.feishu.send_as = "user"

        def read(*args):
            self.bot._cli_run.assert_called_once()
            reaction = self.bot._cli_run.call_args.args[0]
            self.assertEqual(reaction[:3], ["im", "reactions", "create"])
            self.assertEqual(reaction[reaction.index("--as") + 1], "bot")
            self.assertEqual(reaction[reaction.index("--message-id") + 1], "om_request")
            self.assertEqual(json.loads(reaction[reaction.index("--data") + 1]),
                             {"reaction_type": {"emoji_type": "Get"}})
            return self.meta("image", {"image_key": "img_demo"})

        self.bot._cli_run.side_effect = [
            (0, '{"ok":true,"data":{"reaction_id":"reaction_1"}}', ""),
            (0, '{"ok":true,"data":{"chat_id":"oc_test","message_id":"om_out"}}', ""),
        ]
        with patch("im_bridge.feishu_bot.bounded_cli_read", side_effect=read), \
             patch("im_bridge.feishu_bot.bounded_cli_file",
                   return_value=(b"\x89PNG\r\n\x1a\nimage", "image", {})):
            self.bot._handle_event(event(message_type="image", content="[图片]"))
        self.agent.execute.assert_called_once()
        self.assertEqual(self.bot._cli_run.call_args.args[0][:2], ["im", "+messages-reply"])

    def test_reaction_failure_does_not_block_text_reply(self):
        self.config.feishu.acknowledge_reaction = True
        self.bot._cli_run.side_effect = [
            (0, '{"ok":false}', ""),
            (0, '{"ok":true,"data":{"chat_id":"oc_test","message_id":"om_out"}}', ""),
        ]
        with self.assertLogs("im_bridge.feishu_bot", "WARNING") as captured:
            self.bot._handle_event(event())
        self.assertIn("received reaction unavailable", captured.output[0])
        self.agent.execute.assert_called_once()
        self.assertEqual(self.bot._cli_run.call_args.args[0][:2], ["im", "+messages-reply"])

    def test_flat_image_and_file_are_resolved_using_exact_message(self):
        test_cases = [
            ("image", {"image_key": "img_red"}, b"\x89PNG\r\n\x1a\nfixture", ".png"),
            ("file", {"file_key": "file_x","file_name": "../memo.txt"}, b"visible evidence", ".txt"),
        ]
        for number, (kind, body, resource, suffix) in enumerate(test_cases):
            with self.subTest(kind=kind):
                mid = f"om_{number}"
                with patch("im_bridge.feishu_bot.bounded_cli_read", return_value=self.meta(kind, body, mid)) as read, \
                     patch("im_bridge.feishu_bot.bounded_cli_file", return_value=(resource, "download", {})) as fetch:
                    self.bot._handle_event(event(message_type=kind, message_id=mid, content="[媒体]"))
                self.assertIn(f"/open-apis/im/v1/messages/{mid}", read.call_args.args[0])
                self.assertIn("--as", fetch.call_args.args[0])
                local = Path(self.agent.execute.call_args.args[1][0])
                self.assertEqual(local.suffix, suffix)
                self.assertEqual(local.read_bytes(), resource)
                self.assertTrue(local.is_relative_to((self.root / "attachments").resolve()))

    def test_file_and_image_echo_use_private_relative_paths(self):
        for index, (kind, body, payload, option) in enumerate([
            ("file", {"file_key": "file_demo", "file_name": "回传.txt"}, b"file", "--file"),
            ("image", {"image_key": "img_demo"}, b"\x89PNG\r\n\x1a\nimage", "--image")]):
            original = f"om_source{index}"
            with patch("im_bridge.feishu_bot.bounded_cli_read", return_value=self.meta(kind, body, original)), \
                 patch("im_bridge.feishu_bot.bounded_cli_file", return_value=(payload, "download", {})):
                self.bot._handle_event(event(content="/回传附件", message_id=f"om_action{index}", reply_to=original))
            self.assertIn(option, self.calls[index][0])
        self.agent.execute.assert_not_called()

    def test_echo_rejects_other_author_and_does_not_upload(self):
        with patch("im_bridge.feishu_bot.bounded_cli_read", return_value=self.meta(
                "file", {"file_key":"file_x"}, "om_source", sender="ou_other")), \
             patch("im_bridge.feishu_bot.bounded_cli_file") as download:
            self.bot._handle_event(event(content="/回传附件", reply_to="om_source"))
        download.assert_not_called()
        self.assertEqual(self.calls[0][0][:2], ["im", "+messages-reply"])
