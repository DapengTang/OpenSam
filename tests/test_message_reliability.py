"""Offline fault injection for the ordinary IM transports."""
import io
import json
import subprocess
import sys
import threading
import unittest
from unittest.mock import Mock, patch

import test_persona as fixtures
from im_bridge.config_loader import PersonalReplyRule
from im_bridge.feishu_bot import FeishuBot
from im_bridge.message_router import OutgoingMessage
from im_bridge.personal_reply_bot import AT_EVENT, PersonalReplyBot
from im_bridge.reply_delivery import DeliveryUnconfirmed


class ReliabilityTests(unittest.TestCase):
    restart = fixtures.PersonaTests.restart

    def setUp(self):
        fixtures.PersonaTests.setUp(self)
        self.rules = [PersonalReplyRule(g, g, "corp:owner", "owner", "本人", "open-owner")
                      for g in ("first", "second")]
        self.cfg.dingtalk.personal_reply_rules = self.rules
        self.bot = self.receiver()
        self.event = dict(type=AT_EVENT, conversation_id="first", sender_open_dingtalk_id="friend",
                          content="哪个页面？", message_id="one")
        self.draft = {"content": '{"action":"reply","personal_claim":false,"text":"候选甲42"}'}
        self.safe = {"content": '{"safe":true}'}
        self.silent = {"content": '{"action":"silent"}'}
        self.cfg.feishu.private_only = False
        self.cfg.feishu.acknowledge_reaction = False
        self.fs = FeishuBot(self.cfg.feishu, self.router, str(self.dir))
        self.fs._cli_run = Mock(return_value=(0, "", ""))
        self.receipt = (0, '{"ok":true,"data":{"chat_id":"room","message_id":"remote"}}', "")

    def receiver(self):
        self.router.channel_status = Mock()
        bot = PersonalReplyBot(self.cfg.dingtalk, self.router, str(self.dir), self.rules)
        bot._verify_owner = Mock()
        bot._dws_run = Mock(return_value=(0, '{"success":true}', ""))
        return bot

    def states(self):
        with self.router.desktop_store.connect() as db:
            return [row[0] for row in db.execute("SELECT state FROM personal_delivery ORDER BY rowid")]

    def test_write_failure_then_replay_and_duplicate(self):
        store = self.router.desktop_store
        self.flash.side_effect = [self.draft, self.safe]
        with patch.object(store, "receive", side_effect=OSError("disk")), self.assertRaises(OSError):
            self.bot._handle_event(self.event)
        self.router.channel_status.activity.assert_called_once_with(self.bot.status_key, result="reply_failed")
        self.bot._handle_event(self.event)
        self.receiver()._handle_event(self.event)
        self.assertEqual(self.states(), ["confirmed"])
        self.assertEqual(self.flash.call_count, 2)
        self.bot._dws_run.assert_called_once()

    def test_generation_exception_is_visible_and_never_resends(self):
        with patch.object(self.router, "_chat_reply", side_effect=RuntimeError("model")) as model:
            with self.assertRaises(RuntimeError):
                self.bot._handle_event(self.event)
            self.router.channel_status.activity.assert_called_once_with(self.bot.status_key, result="reply_failed")
            self.bot._handle_event(self.event)
            model.assert_called_once()
        self.assertEqual(self.states(), ["failed"])
        self.bot._dws_run.assert_not_called()

    def test_only_confirmed_history_survives_restart(self):
        self.flash.side_effect = [self.draft, self.safe, self.silent]
        self.bot._handle_event(self.event)
        self.restart()
        self.routes.knowledge_route = Mock(return_value=None)
        self.receiver()._handle_event(dict(self.event, message_id="two"))
        self.assertIn("候选甲42", str(self.flash.call_args_list[2:]))

    def test_rejection_is_excluded_from_history(self):
        self.flash.side_effect = [self.draft, self.safe, self.silent]
        self.bot._dws_run.return_value = (0, '{"success":false}', "")
        with self.assertRaises(RuntimeError):
            self.bot._handle_event(self.event)
        self.bot._handle_event(dict(self.event, message_id="two"))
        self.assertNotIn("候选甲42", str(self.flash.call_args_list[2:]))
        self.assertEqual(self.states(), ["unknown", "silent"])

    def test_partial_send_no_retry(self):
        self.flash.side_effect = [self.draft, self.safe, self.silent]
        self.bot._dws_run.side_effect = [(0, '{"success":true}', ""), TimeoutError()]
        with patch("im_bridge.personal_reply_bot.chunks", return_value=["A", "B", "C"]), self.assertRaises(TimeoutError):
            self.bot._handle_event(self.event)
        self.assertEqual(self.states(), ["unknown"])
        self.bot._handle_event(self.event)
        self.bot._handle_event(dict(self.event, message_id="two"))
        self.assertEqual(self.bot._dws_run.call_count, 2)
        self.assertNotIn("候选甲42", str(self.flash.call_args_list[2:]))

    def test_revocation_during_generation_stops_delivery(self):
        self.flash.side_effect = [self.draft, self.safe]
        self.bot._verify_owner.side_effect = lambda: self.cfg.dingtalk.personal_reply_rules.clear()
        self.bot._handle_event(self.event)
        self.bot._dws_run.assert_not_called()
        self.router.channel_status.activity.assert_called_once_with(self.bot.status_key, result="reply_failed")

    def test_subprocess_dies_after_send_claim(self):
        # A real abrupt exit leaves a committed claim, never an automatic replay.
        program = """
import json, os, sys
from unittest.mock import Mock
from im_bridge.config_loader import Config, SessionConfig, PersonalReplyRule
from im_bridge.message_router import MessageRouter, OutgoingMessage
from im_bridge.personal_reply_bot import PersonalReplyBot
cfg = Config(session=SessionConfig(enabled=True, db_path=sys.argv[1]))
rule = PersonalReplyRule("first","first","corp:owner","owner","本人","open-owner")
cfg.dingtalk.personal_reply_rules=[rule]
agent=Mock(); agent.name="fixture"; agent.working_dir=sys.argv[2]
router=MessageRouter(cfg, agent)
router._process_message=Mock(return_value=OutgoingMessage("result"))
bot=PersonalReplyBot(cfg.dingtalk,router,sys.argv[2],[rule])
bot._verify_owner=Mock()
bot._acknowledge=Mock()
bot._dws_run=lambda *a, **kw: os._exit(72)
bot._handle_event(json.loads(sys.argv[3]))
"""
        run = subprocess.run([sys.executable, "-c", program, str(self.cfg.session.db_path),
                              str(self.dir), json.dumps(self.event)], timeout=20)
        self.assertEqual(run.returncode, 72)
        self.assertEqual(self.states(), ["sending"])
        self.bot._check_interrupted()
        self.router.channel_status.activity.assert_called_once_with(self.bot.status_key, result="delivery_unconfirmed")
        self.bot._handle_event(self.event)
        self.assertEqual(self.states(), ["unknown"])
        self.flash.assert_not_called()
        self.bot._dws_run.assert_not_called()

    def test_cross_group_parallel_and_same_group_fifo(self):
        blocked, release, other = threading.Event(), threading.Event(), threading.Event()
        order = []
        def complete(*args, **kwargs):
            body = str((args, kwargs))
            if "first-A" in body:
                order.append("A")
                blocked.set()
                release.wait(8)
            elif "second-B" in body:
                order.append("B")
                other.set()
            else:
                order.append("C")
            return self.silent
        self.flash.side_effect = complete
        rows = [dict(self.event, conversation_id=g, message_id=m, content=g+"-"+m)
                for g, m in (("first","A"), ("first","C"), ("second","B"))]
        stream = io.StringIO("".join(json.dumps(r)+"\n" for r in rows))
        worker = threading.Thread(target=self.bot._read_stdout, args=(Mock(stdout=stream), "personal"))
        worker.start()
        try:
            self.assertTrue(blocked.wait(4))
            self.assertTrue(other.wait(4))
            self.assertNotIn("C", order)
        finally:
            release.set()
            worker.join(10)
        self.assertFalse(worker.is_alive())
        self.assertEqual(order[-1], "C")

    def test_feishu_health_and_no_format_retry(self):
        event = dict(type="im.message.receive_v1", sender_id="author", message_id="om_test",
                     chat_id="room", chat_type="p2p", message_type="text", content={"text":"问题"})
        def respond(router, msg, deliver):
            return deliver(OutgoingMessage(text="答复"))
        with patch("im_bridge.reception_dispatcher.dispatch_reply", side_effect=respond):
            for raw in ("", "broken", '{"ok":true}', '[]',
                        '{"ok":true,"data":{"chat_id":"other","message_id":"id"}}',
                        '{"ok":true,"data":{"chat_id":"room","message_id":" "}}'):
                self.fs._cli_run.return_value = (0, raw, "")
                with self.assertRaises(DeliveryUnconfirmed):
                    self.fs._handle_event(event)
                self.router.channel_status.activity.assert_called_with("feishu", result="投递待核实")
            self.fs._cli_run.return_value = (0, '{"ok":false}', "")
            with self.assertRaises(DeliveryUnconfirmed):
                self.fs._handle_event(event)
            self.router.channel_status.activity.assert_called_with("feishu", result="投递失败")
            self.fs._cli_run.return_value = self.receipt
            self.fs._handle_event(event)
            self.router.channel_status.activity.assert_called_with("feishu", result="答复已投递")
        self.fs._cli_run.reset_mock()
        self.fs._cli_run.side_effect = [self.receipt, (0, "", "")]
        with self.assertRaises(DeliveryUnconfirmed):
            self.fs._send_reply("om_q", "room", OutgoingMessage(text="资料"*3000))
        self.assertEqual(self.fs._cli_run.call_count, 2)

    def test_mentions_require_bot_identity(self):
        self.cfg.feishu.only_reply_when_mentioned = True
        event = dict(type="im.message.receive_v1", sender_id="author", message_id="om_test",
                     chat_id="room", chat_name="示例", chat_type="group", message_type="text",
                     content={"text":"@_user_1 问题"})
        own = {"id":{"open_id":"ou_self"}, "key":"@_user_1"}
        other = {"id":{"open_id":"ou_other"}}
        self.fs._cli_run.return_value = (0, '{"code":0,"bot":{"open_id":"ou_self"}}', "")
        with patch("im_bridge.reception_dispatcher.dispatch_reply") as route:
            for mentions in ([], [other], [{"name":"机器人"}]):
                self.fs._handle_event(dict(event, mentions=mentions))
            route.assert_not_called()
            self.fs._handle_event(dict(event, mentions=[other, own]))
            route.assert_called_once()
            with patch.object(self.fs, "_bot_identity", return_value=""):
                self.fs._handle_event(dict(event, mentions=[own]))
            route.assert_called_once()

    def test_queued_recovery_and_replay(self):
        with self.router.desktop_store.connect() as db:
            db.execute("INSERT INTO personal_delivery VALUES (?, 'queued')",
                       (self.bot._prefix(self.rules[0]) + "one",))
        self.bot._check_interrupted()
        self.router.channel_status.activity.assert_called_once_with(self.bot.status_key, result="reply_failed")
        self.assertEqual(self.states(), [])
        self.flash.side_effect = [self.draft, self.safe]
        self.bot._read_stdout(Mock(stdout=io.StringIO(json.dumps(self.event)+"\n")), "personal")
        self.assertEqual(self.states(), ["confirmed"])
        self.bot._dws_run.assert_called_once()

    def test_queue_pressure_preserves_every_group_order(self):
        received = {"first": [], "second": []}
        rows = [dict(self.event, conversation_id=g, message_id=str(i))
                for i in range(80) for g in received]
        def capture(event):
            received[event["conversation_id"]].append(int(event["message_id"]))
        with patch.object(self.bot, "_handle_event", side_effect=capture):
            stream = io.StringIO("".join(json.dumps(r)+"\n" for r in rows))
            self.bot._read_stdout(Mock(stdout=stream), "personal")
        for seen in received.values():
            self.assertEqual(seen, list(range(80)))
        self.assertEqual(self.states(), [])

    def test_transport_exception_on_first_segment(self):
        self.fs._cli_run.side_effect = TimeoutError("offline")
        with self.assertRaises(DeliveryUnconfirmed):
            self.fs._send_reply("om_in", "room", OutgoingMessage(text="x"*6000))
        self.fs._cli_run.assert_called_once()

    def test_topic_migration_is_repeatable(self):
        from im_bridge.desktop_store import DesktopStore
        self.cfg.agent.topic_routing = True
        for _ in range(2):
            with DesktopStore(self.cfg).connect() as db:
                self.assertEqual(db.execute("PRAGMA integrity_check").fetchone()[0], "ok")
