"""Owner feedback in the real Stream router; synthetic DWS history, no network."""

import json
import time
import unittest
from unittest.mock import patch

import test_ding_inbox as base

from im_bridge import ding_feedback as f
from im_bridge import ding_inbox as di


class FeedbackTests(unittest.TestCase):
    setUp = base.InboxTests.setUp
    restart = base.InboxTests.restart
    save = base.InboxTests.save
    answer = base.InboxTests.answer
    latest = base.InboxTests.latest
    cmd = base.InboxTests.cmd
    receive = base.InboxTests.receive

    def run_dws(self, args, **kw):
        if "--conversation-id" in args:
            return 0, json.dumps({"messages": self.dm}), ""
        return base.InboxTests.run_dws(self, args, **kw)

    def incoming(self, text, notice=None, quoted=True, mid="cmd", actor="me"):
        notice = notice or self.notify.call_args.args[1]
        sent = {
            "messageId": "n",
            "conversationId": "bot-dm",
            "senderId": "bot",
            "text": notice,
        }
        m = {
            "conversationId": "bot-dm",
            "messageId": mid,
            "senderId": actor,
            "text": text,
        }
        if quoted:
            m["quotedMessage"] = dict(sent)
        self.dm = [m, sent]
        with patch(
            "im_bridge.reception_dispatcher.dispatch_reply",
            side_effect=AssertionError("misrouted"),
        ):
            self.bot._process(
                {
                    "conversationType": "1",
                    "conversationId": "bot-dm",
                    "robotCode": "robot",
                    "senderStaffId": "staff",
                    "senderCorpId": "corp",
                    "msgtype": "text",
                    "msgId": mid,
                    "text": {"content": text},
                }
            )

    def test_quoted_cancel(self):
        self.receive()
        self.incoming("不用回了，，我已经回过了")
        self.assertEqual(self.latest()["state"], "cancelled")
        self.assertFalse(self.calls)

    def test_approved_exactly_once(self):
        self.receive()
        alert = self.notify.call_args.args[1]
        self.incoming("就这么回", alert)
        self.incoming("就这么回", alert)
        self.assertEqual(len(self.calls), 1)
        self.assertEqual(self.calls[0][7], "id1")

    def test_single_unquoted(self):
        self.receive()
        self.incoming("就这么回", quoted=False)
        self.assertEqual(len(self.calls), 1)

    def test_handoff_not_implicit_send(self):
        self.receive()
        self.incoming("麻烦执行一下，开通权限", quoted=False)
        self.assertIn("未执行", self.notify.call_args.args[1])
        self.assertEqual(self.latest()["state"], "pending")
        self.assertFalse(self.calls)

    def test_multi_and_quote(self):
        a = self.receive()
        original = self.notify.call_args.args[1]
        self.receiver._handle_event(dict(self.event, message_id="id2"))
        self.incoming("就这么回", quoted=False)
        self.assertIn("多条", self.notify.call_args.args[1])
        self.assertFalse(self.calls)
        self.incoming("就这么回", original, mid="second")
        self.assertEqual(self.inbox.row(a.split("-")[0])["state"], "sent")
        self.assertEqual(self.latest()["state"], "pending")

    def test_rewrite_and_stale_quote(self):
        self.receive()
        old = self.notify.call_args.args[1]
        self.incoming("改成 明天确认", old)
        self.assertEqual(self.latest()["draft"], "明天确认")
        self.incoming("就这么回", old, mid="late")
        self.assertIn("新版", self.notify.call_args.args[1])
        self.assertFalse(self.calls)

    def test_unknown_quote_or_sender(self):
        self.receive()
        old = self.notify.call_args.args[1]
        self.incoming("发送", old + "改过")
        self.incoming("发送", old, actor="other")
        self.assertFalse(self.calls)

    def test_notice_readonly(self):
        self.answer("notice", "")
        self.receive()
        old = self.notify.call_args.args[1]
        self.incoming("帮我执行这个操作，调整白名单", old, False)
        self.assertIn("未执行", self.notify.call_args.args[1])
        self.incoming("就这么回", old, mid="send")
        self.assertIn("仅提醒", self.notify.call_args.args[1])
        self.assertFalse(self.calls)

    def test_wake_followup_timeout(self):
        self.save(di.Rule(kind="direct", target="alice", name="A", mode="live"))
        path = self.store.path.with_name("ding-lookup.signal")
        path.touch()
        result = di.Decision(
            action="notice", draft="", reason="等待本机只读核对", personal_claim=False
        )
        with (
            patch.object(di, "evaluate", return_value=result),
            patch("os.utime", wraps=__import__("os").utime) as touch,
        ):
            self.inbox.receive(self.acct.profile, dict(self.event, type=di.DIRECT))
            touch.assert_any_call(path, None, follow_symlinks=False)
        self.assertEqual(self.latest()["state"], "investigating")
        self.incoming("请查一下原因再回复", quoted=False)
        self.assertIn("正在只读查证", self.notify.call_args.args[1])
        with patch.object(time, "time", return_value=time.time() + 181):
            f.sweep(self.inbox)
        self.assertEqual(self.latest()["state"], "pending")
        self.assertEqual(self.latest()["version"], 2)
        self.assertIn("超时", self.latest()["reason"])
        self.assertFalse(self.calls)

    def test_manual_reply(self):
        self.receive()
        me = {
            "messageId": "m",
            "senderId": "me",
            "conversationId": "group",
            "quotedMessage": {"messageId": "other"},
        }
        self.messages.insert(0, me)
        f.sweep(self.inbox)
        self.assertEqual(self.latest()["state"], "pending")
        me["quotedMessage"]["messageId"] = "id1"
        f.sweep(self.inbox)
        self.assertEqual(self.latest()["state"], "answered")
        self.assertFalse(self.calls)

    def test_expiry_reminder_once(self):
        self.receive()
        with patch.object(time, "time", return_value=time.time() + 1550):
            f.sweep(self.inbox)
            f.sweep(self.inbox)
        self.assertEqual(self.notify.call_count, 2)

    def test_replayed_text_not_rebound(self):
        self.receive()
        self.incoming("不用回了", quoted=False)
        self.assertEqual(self.latest()["state"], "cancelled")
        self.receiver._handle_event(dict(self.event, message_id="id2"))
        self.incoming("不用回了", quoted=False)
        self.assertEqual(self.latest()["state"], "pending")

    def test_ambiguous_confirmation_does_not_send(self):
        self.receive()
        self.incoming("好的", quoted=True)
        self.assertEqual(self.latest()["state"], "pending")
        self.assertFalse(self.calls)

    def test_self_reply_without_quote_direct(self):
        self.save(di.Rule(kind="direct", target="alice", name="A", mode="live"))
        self.inbox.receive(self.acct.profile, dict(self.event, type=di.DIRECT))
        self.messages.insert(
            0,
            {
                "messageId": "m",
                "senderId": "me",
                "conversationId": "group",
                "messageType": "text",
                "text": "已回",
            },
        )
        f.sweep(self.inbox)
        self.assertEqual(self.latest()["state"], "answered")
        self.assertFalse(self.calls)

    def test_mismatched_quote_fails_closed(self):
        self.receive()
        self.incoming("发送", "看起来像通知的其他消息")
        self.assertEqual(self.latest()["state"], "pending")
        self.assertFalse(self.calls)

    def test_fresh_history_required(self):
        self.receive()
        with patch.object(f, "history", side_effect=TimeoutError):
            self.incoming("就这么回")
        self.assertIn("无法核对", self.notify.call_args.args[1])
        self.assertFalse(self.calls)

    def test_changed_rules(self):
        self.receive()
        old = self.notify.call_args.args[1]
        self.rule.mode = "off"
        self.save()
        self.incoming("就这么回", old)
        self.assertEqual(self.latest()["state"], "changed")
        self.assertFalse(self.calls)

    def test_interrupted_lookup_no_replay(self):
        ref = self.receive()
        code = ref.split("-")[0]
        row = self.inbox.row(code)
        self.inbox.change(row, "investigating")
        box = base.Inbox(self.cfg, self.router)
        self.assertEqual(box.row(code)["state"], "interrupted")
        self.assertFalse(self.calls)
