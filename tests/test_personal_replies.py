import json
import tempfile
import unittest
from pathlib import Path
from unittest.mock import Mock, patch

from im_bridge.agent_base import AgentResult
from im_bridge.codex_client import CodexClient
from im_bridge.config_loader import Config, PersonalReplyRule, SessionConfig, load_config, validate_config
from im_bridge.message_router import IncomingMessage, MessageRouter, OutgoingMessage
from im_bridge.personal_reply_bot import AT_EVENT, PersonalReplyBot, start_personal_replies


class PersonalRepliesTests(unittest.TestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory()
        self.addCleanup(self.temp.cleanup)
        self.rule = PersonalReplyRule("cid-personal", "例子群", "corp:owner", "owner", "账号本人", "owner-open")
        self.config = Config(session=SessionConfig(enabled=True, db_path=str(Path(self.temp.name) / "sessions.db")))
        self.config.codex.cli_working_dir = self.temp.name
        self.config.dingtalk.mode = "stream"
        self.config.dingtalk.app_key = "bot"
        self.config.dingtalk.app_secret = "test"
        self.config.dingtalk.allow_group_only = True
        self.config.dingtalk.allowed_groups = [{"conversation_id": "cid-existing"}]
        self.config.dingtalk.personal_reply_rules = [self.rule]
        self.agent = Mock()
        self.agent.name = "test-agent"
        self.agent.working_dir = self.temp.name
        self.agent.execute.side_effect = lambda *a, **k: AgentResult(True, text="好的，收到", native_session_id="native-" + k["session_ctx"].session_id)
        self.router = MessageRouter(self.config, self.agent)
        self.addCleanup(self.router.registry.close)
        self.bot = PersonalReplyBot(self.config.dingtalk, self.router, self.temp.name, [self.rule])
        self.bot._verify_owner = Mock()
        self.bot._dws_run = Mock(return_value=(0, '{"success":true,"result":{"openTaskId":"task"}}', ""))

    def event(self, **kw):
        return dict(type=AT_EVENT, conversation_id="cid-personal", sender_open_dingtalk_id="friend",
                    message_id="m1", sender="群友", content="@账号本人 今天聊什么？") | kw

    def test_only_real_owner_mentions_in_exact_group_send_as_user(self):
        for event in [self.event(type="user_im_message_receive_group"), self.event(conversation_id="cid-other"),
                      self.event(sender_open_dingtalk_id="owner-open"), self.event(sender_open_dingtalk_id=""),
                      self.event(type="user_im_message_receive_o2o_all"), self.event(message_id="", event_id="not-a-message-id"),
                      self.event(content="")]:
            self.bot._handle_event(event)
        self.agent.execute.assert_not_called()
        self.bot._dws_run.assert_not_called()
        before = self.router.desktop_store.policy("dingtalk")
        self.bot._handle_event(self.event())
        self.bot._handle_event(self.event())
        self.assertEqual(self.agent.execute.call_count, 1)
        args = self.bot._dws_run.call_args.args[0]
        self.assertEqual(args[args.index("--as") + 1], "user")
        self.assertEqual(args[args.index("--group") + 1], "cid-personal")
        self.assertEqual(args[1], "+messages-reply")
        self.assertEqual(args[args.index("--message-id") + 1], "m1")
        self.assertEqual(args[args.index("--content") + 1], "好的，收到")
        self.assertIn("--idempotency-key", args)
        self.assertEqual(self.router.desktop_store.policy("dingtalk"), before)

    def test_personal_context_survives_restart_without_affecting_other_group(self):
        normal = IncomingMessage("dingtalk", "原群问题", "text", "cid-existing", "friend", bot_instance="enterprise", platform_msg_id="old1")
        self.router.process(normal)
        self.bot._handle_event(self.event(content="/to S01 你好"))
        contexts = [call.kwargs["session_ctx"] for call in self.agent.execute.call_args_list]
        self.assertNotEqual(contexts[0].session_id, contexts[1].session_id)
        self.assertEqual(contexts[0].reply_as, "")
        self.assertEqual(contexts[1].reply_as, self.rule.user_name)
        router2 = MessageRouter(self.config, self.agent)
        self.addCleanup(router2.registry.close)
        self.bot.router = router2
        self.bot._handle_event(self.event(message_id="m2"))
        latest = self.agent.execute.call_args.kwargs["session_ctx"]
        self.assertEqual(latest.native_session_id, "native-" + contexts[1].session_id)
        self.assertEqual(latest.session_id, contexts[1].session_id)
        normal.platform_msg_id = "old2"
        self.router.process(normal)
        self.assertEqual(self.agent.execute.call_args.kwargs["session_ctx"].session_id, contexts[0].session_id)
        normal.platform_msg_id = "redirect"
        self.router.process(normal, target_session_id=contexts[1].session_id)
        self.assertEqual(self.agent.execute.call_count, 4)
        # Deduplication survives a receiver restart as well.
        self.bot._seen_msg_ids.clear()
        previous_calls = self.bot._dws_run.call_count
        self.bot._handle_event(self.event(message_id="m2"))
        self.assertEqual(self.agent.execute.call_count, 4)
        self.assertEqual(self.bot._dws_run.call_count, previous_calls)

    def test_router_rejects_invalid_personal_scope(self):
        for chat, direct, event_type in [("cid-other", False, AT_EVENT), ("cid-personal", True, AT_EVENT),
                                         ("cid-personal", False, "user_im_message_receive_group")]:
            reply = self.router.process(IncomingMessage("dingtalk", "你好", "text", chat, "friend",
                bot_instance=self.rule.bot_instance, platform_msg_id="bad", is_direct=direct, raw={"type": event_type}))
            self.assertEqual(reply.text, "")
        self.agent.execute.assert_not_called()

    def test_failed_generation_does_not_send_internal_error(self):
        self.router.channel_status = Mock()
        self.agent.execute.side_effect = None
        self.agent.execute.return_value = AgentResult(False, error="internal failure")
        self.bot._handle_event(self.event())
        self.assertEqual([call.args[0][1] for call in self.bot._dws_run.call_args_list], ["+messages-add-emoji"])
        self.router.channel_status.activity.assert_called_once_with(self.bot.status_key, result="reply_failed")

    def test_visible_local_diagnostics_are_never_sent_as_owner(self):
        self.bot._acknowledge = Mock()
        for index, text in enumerate((
            "找不到指定 Agent，请检查设置中的点名标识。",
            "请为此入口配置可用的默认 Agent。",
            "上游模型调用失败，请检查设置。",
            "图片无法读取，请重新发送原图。内部诊断",
        )):
            error = OutgoingMessage(text=text, status="failed", user_visible_error=True)
            with patch.object(self.router, "process", return_value=error):
                self.bot._handle_event(self.event(message_id=f"error-{index}"))
        self.bot._dws_run.assert_not_called()

    def test_account_mismatch_fails_closed(self):
        bot = PersonalReplyBot(self.config.dingtalk, self.router, self.temp.name, [self.rule])
        bot._dws_run = Mock(return_value=(0, json.dumps(dict(authenticated=True, user_id="another", corp_id="corp")), ""))
        with self.assertRaises(RuntimeError):
            bot._verify_owner()
        self.assertEqual(bot._dws_base_args()[1:], ["--profile", "corp:owner"])

    def test_prompt_identity_is_local_to_each_call(self):
        client = CodexClient(self.config.codex)
        personal = client._build_prompt("你好", [], reply_as=self.rule.user_name)
        ordinary = client._build_prompt("你好", [])
        self.assertIn("按账号本人的第一人称", personal)
        self.assertNotIn("按账号本人的第一人称", ordinary)
        self.assertIn("[用户消息]", ordinary)

    def test_config_opt_in_and_validation(self):
        path = Path(self.temp.name) / "config.yaml"
        path.write_text("dingtalk:\n  enabled: false\n")
        self.assertEqual(load_config(path).dingtalk.personal_reply_rules, [])
        self.assertEqual(validate_config(self.config), [])
        self.config.dingtalk.personal_reply_rules.append(self.rule)
        self.assertTrue(validate_config(self.config))
        self.config.dingtalk.personal_reply_rules = []
        with patch("im_bridge.personal_reply_bot.threading.Thread") as thread:
            self.assertEqual(start_personal_replies(self.config, self.router), [])
            thread.assert_not_called()

    def test_shutdown_only_terminates_owned_consumer(self):
        process = Mock()
        process.poll.return_value = None
        self.bot._process = process
        self.bot.stop()
        process.terminate.assert_called_once_with()
        process.wait.assert_called_once_with(timeout=10)

    def test_stop_during_auth_does_not_start_orphan_consumer(self):
        self.bot._verify_owner.side_effect = self.bot.stop
        with patch("im_bridge.personal_reply_bot.subprocess.Popen") as popen:
            self.bot.start()
            popen.assert_not_called()

    def test_stop_during_generation_prevents_late_send(self):
        def generate(*args, **kwargs):
            self.bot.stop()
            return AgentResult(True, text="不发送")
        self.agent.execute.side_effect = generate
        self.bot._handle_event(self.event())
        self.assertEqual([call.args[0][1] for call in self.bot._dws_run.call_args_list], ["+messages-add-emoji"])

    def test_failed_or_unknown_send_is_not_retried(self):
        self.router.channel_status = Mock()
        for result in [{"success": False}, {"success": True, "result": {"success": False}},
                       {"unrecognized": True}, [], {}, {"failedCount": 1}]:
            self.assertFalse(self.bot._send_accepted(result))
        self.assertTrue(self.bot._send_accepted({"result": {"openTaskId": "task"}}))
        self.bot._dws_run.return_value = (0, '{"result":{"success":false}}', "")
        with self.assertRaises(RuntimeError):
            self.bot._handle_event(self.event())
        self.bot._handle_event(self.event())
        self.assertEqual([call.args[0][1] for call in self.bot._dws_run.call_args_list],
                         ["+messages-add-emoji", "+messages-reply"])
        self.router.channel_status.activity.assert_called_once_with(self.bot.status_key, result="delivery_unconfirmed")

    def test_acknowledgement_targets_original_message_before_agent(self):
        def generate(*args, **kwargs):
            self.bot._dws_run.assert_called_once()
            command = self.bot._dws_run.call_args.args[0]
            self.assertEqual(command[1], "+messages-add-emoji")
            self.assertEqual(command[command.index("--conversation-id") + 1], self.rule.conversation_id)
            self.assertEqual(command[command.index("--msg-id") + 1], "m1")
            self.assertEqual(command[command.index("--emoji") + 1], "收到")
            return AgentResult(True, text="已回答")
        self.agent.execute.side_effect = generate
        self.bot._handle_event(self.event())
        self.assertEqual(self.bot._dws_run.call_count, 2)

    def test_acknowledgement_failure_still_quotes_reply(self):
        self.bot._dws_run.side_effect = [(1, '{"success":false}', "reaction failed"),
                                       (0, '{"result":{"openTaskId":"reply-task"}}', "")]
        self.bot._handle_event(self.event())
        self.agent.execute.assert_called_once()
        self.assertEqual(self.bot._dws_run.call_args.args[0][1], "+messages-reply")

    def test_long_reply_chunks_quote_same_source_with_distinct_keys(self):
        self.agent.execute.side_effect = None
        body = "这是长回复。" * 600
        self.agent.execute.return_value = AgentResult(True, text=body)
        self.bot._handle_event(self.event(quoted_message={"message_id": "older-message"}))
        commands = [c.args[0] for c in self.bot._dws_run.call_args_list if c.args[0][1] == "+messages-reply"]
        self.assertGreater(len(commands), 1)
        self.assertTrue(all(cmd[cmd.index("--message-id") + 1] == "m1" for cmd in commands))
        self.assertEqual("".join(cmd[cmd.index("--content") + 1] for cmd in commands), body)
        self.assertEqual(len({cmd[cmd.index("--idempotency-key") + 1] for cmd in commands}), len(commands))

    def test_rejected_message_never_runs_acknowledgement_hook(self):
        acknowledge = Mock()
        self.router.process(IncomingMessage("dingtalk", "你好", "text", "cid-denied", "friend",
            bot_instance="enterprise", platform_msg_id="bad"), on_accepted=acknowledge)
        acknowledge.assert_not_called()


if __name__ == "__main__":
    unittest.main()
