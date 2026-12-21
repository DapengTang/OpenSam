import json
import time
from unittest.mock import patch
import unittest

import test_loop_intake as base
from im_bridge import ding_inbox as r
from im_bridge.config_loader import PersonalReplyRule
from im_bridge.ding_inbox_runtime import Inbox, subscriptions, token
from im_bridge.dingtalk_stream_bot import DingTalkStreamBot
from im_bridge.personal_reply_bot import PersonalReplyBot


class InboxTests(unittest.TestCase):
    restart = base.IntakeTests.restart

    def setUp(self):
        base.IntakeTests.setUp(self)
        dt = self.cfg.dingtalk
        dt.mode = "stream"
        dt.robot_code = "robot"
        self.acct = PersonalReplyRule(
            "group", "项目", "corp:staff", "staff", "主人", "me"
        )
        dt.personal_reply_rules = [self.acct]
        self.cfg.server.file_storage = str(self.dir)
        self.store = self.router.desktop_store
        self.store.save_policy(
            "dingtalk",
            dict(
                group_mode="allowlist",
                direct_mode="allowlist",
                users=[
                    dict(id="staff", corp_id="corp", task_owner="yes"),
                    dict(id="other", corp_id="corp"),
                ],
                groups=[],
            ),
        )
        self.inbox = self.router.ding_inbox = Inbox(self.cfg, self.router)
        self.notify = self.enterContext(
            patch.object(self.inbox, "notify", return_value=True)
        )
        self.calls = []
        self.dws = self.enterContext(
            patch.object(PersonalReplyBot, "_dws_run", side_effect=self.run_dws)
        )
        self.bot = DingTalkStreamBot(dt, self.router, str(self.dir))
        self.receiver = PersonalReplyBot(dt, self.router, str(self.dir), [self.acct])
        self.event = dict(
            type=r.AT,
            conversation_id="group",
            message_id="id1",
            sender_open_dingtalk_id="alice",
            content="今晚发布吗",
        )
        self.rule = r.Rule(
            target="group", name="项目", kind="group", prompt="发布先问我", mode="live"
        )
        self.messages = [
            dict(messageId="id1", senderId="alice", conversationId="group")
        ]
        self.accepted = {"openMessageId": "sent-id", "openConversationId": "group"}
        self.answer("ask")

    def answer(self, action, draft="请确认", safe=True):
        def model(model, messages, *a, **kw):
            value = dict(
                action=action, reason="依据", draft=draft, personal_claim=False
            )
            if "审核候选" in messages[0]["content"]:
                value = dict(safe=safe)
            return {"content": json.dumps(value)}

        self.flash.side_effect = model

    def run_dws(self, args, **kw):
        if args[0] == "auth":
            data = dict(authenticated=True, corp_id="corp", user_id="staff")
        elif args[1] == "+chat-messages":
            data = dict(messages=self.messages)
        elif args[1] == "+messages-reply":
            self.calls.append(args)
            data = self.accepted
        else:
            raise AssertionError(args)
        return 0, json.dumps(data), ""

    def save(self, *rules):
        rev = self.client.get("/ding-inbox").json()["revision"]
        cfg = r.Settings(rules=list(rules) or [self.rule])
        payload = r.Edit(settings=cfg, revision=rev).model_dump()
        res = self.client.put("/ding-inbox", json=payload)
        self.assertEqual(res.status_code, 200, res.text)
        return res.json()

    def cmd(self, text, who="staff"):
        self.bot._process(
            dict(
                conversationType="1",
                conversationId="bot-dm",
                robotCode="robot",
                senderStaffId=who,
                senderCorpId="corp",
                msgtype="text",
                msgId="control",
                text={"content": text},
            )
        )

    def latest(self):
        return self.client.get("/ding-inbox").json()["recent"][0]

    def receive(self):
        self.save()
        self.receiver._handle_event(self.event)
        return token(self.latest())

    def test_owner_approval_from_stream_and_duplicate(self):
        ref = self.receive()
        self.assertIn(ref, self.notify.call_args.args[1])
        self.cmd("发送 " + ref, "other")
        self.assertFalse(self.calls)
        self.cmd("发送 " + ref)
        self.cmd("发送 " + ref)
        self.receiver._handle_event(self.event)
        self.assertEqual(len(self.calls), 1)
        self.assertEqual(self.latest()["state"], "sent")
        self.assertEqual(
            self.calls[0][2:10],
            [
                "--as",
                "user",
                "--group",
                "group",
                "--message-id",
                "id1",
                "--content",
                "请确认",
            ],
        )

    def test_auto_review(self):
        self.answer("send")
        self.receive()
        self.assertEqual(self.latest()["state"], "sent")
        self.notify.assert_not_called()
        self.assertEqual(len(self.calls), 1)

    def test_veto(self):
        self.answer("send", safe=False)
        self.receive()
        self.assertEqual(self.latest()["state"], "pending")
        self.assertFalse(self.calls)

    def test_edit_rewrite_and_old_version(self):
        old = self.receive()
        self.cmd("改稿 " + old + " 好的")
        self.cmd("发送 " + old)
        self.assertFalse(self.calls)
        self.assertEqual(self.latest()["draft"], "好的")
        self.answer("send", "更谨慎")
        self.cmd("重拟 " + token(self.latest()) + " 改得谨慎些")
        self.assertFalse(self.calls)
        self.cmd("发送 " + token(self.latest()))
        self.assertIn("更谨慎", self.calls[0])

    def test_observe_and_no_reaction(self):
        self.rule.mode = "observe"
        self.receive()
        self.assertEqual(self.latest()["state"], "observe_ask")
        self.notify.assert_not_called()
        self.dws.assert_not_called()

    def test_member_only(self):
        self.rule.only_members = True
        self.rule.members = [
            r.Member(target="alice", name="同事", mode="draft", prompt="成员规则")
        ]
        self.answer("send")
        self.save()
        self.receiver._handle_event(dict(self.event, sender_open_dingtalk_id="bob"))
        self.receiver._handle_event(dict(self.event, sender_open_dingtalk_id="me"))
        self.flash.assert_not_called()
        self.receiver._handle_event(self.event)
        self.assertIn("成员规则", str(self.flash.call_args_list[0]))
        self.assertEqual(self.latest()["state"], "pending")

    def test_named_direct(self):
        self.save(r.Rule(target="alice", kind="direct", name="A", mode="live"))
        event = dict(self.event, type=r.DIRECT)
        for bad in (
            dict(event, sender_open_dingtalk_id="bob"),
            dict(event, type=r.GROUP),
        ):
            self.inbox.receive("corp:staff", bad)
        self.flash.assert_not_called()
        self.inbox.receive("corp:staff", event)
        self.cmd("发送 " + token(self.latest()))
        self.assertEqual(self.calls[0][4:6], ["--open-dingtalk-id", "alice"])

    def test_only_known_rule_subscriptions(self):
        self.rule.trigger = "all"
        cfg = r.Settings(
            rules=[self.rule, r.Rule(target="alice", kind="direct", name="A")]
        )
        self.assertEqual(
            subscriptions(cfg)["direct:alice"][2:5],
            [r.DIRECT, "--open-dingtalk-id", "alice"],
        )
        self.assertEqual(
            subscriptions(cfg)["group:group"][2:5], [r.GROUP, "--group", "group"]
        )
        self.save(self.rule)
        self.receiver._handle_event(self.event)
        self.flash.assert_not_called()
        self.inbox.receive("corp:staff", dict(self.event, type=r.GROUP))
        self.assertEqual(self.latest()["state"], "pending")
        cfg.paused = True
        self.assertEqual(subscriptions(cfg), {})

    def test_revoke_and_version(self):
        ref = self.receive()
        self.rule.mode = "off"
        self.save()
        self.cmd("发送 " + ref)
        self.assertFalse(self.calls)
        self.assertEqual(self.latest()["state"], "changed")
        self.assertEqual(
            self.client.get("/ding-inbox?revision=1").json()["settings"]["rules"][0][
                "mode"
            ],
            "live",
        )

    def test_restart_timeout(self):
        ref = self.receive()
        new = Inbox(self.cfg, self.router)
        self.assertEqual(new.row(ref.split("-")[0])["state"], "pending")
        with patch.object(time, "time", return_value=time.time() + 4000):
            self.cmd("发送 " + ref)
        self.assertFalse(self.calls)

    def test_mine_already(self):
        ref = self.receive()
        self.messages.insert(
            0, dict(messageId="recent", senderId="me", conversationId="group")
        )
        self.cmd("发送 " + ref)
        self.assertFalse(self.calls)
        self.assertEqual(self.latest()["state"], "answered")

    def test_unknown_does_not_retry(self):
        self.accepted = {"success": True}
        ref = self.receive()
        self.cmd("发送 " + ref)
        self.cmd("发送 " + ref)
        self.assertEqual(len(self.calls), 1)
        self.assertEqual(self.latest()["state"], "unknown")

    def test_notification_failure_never_auto_sends(self):
        self.notify.return_value = False
        ref = self.receive()
        self.assertEqual(self.latest()["notice"], "unknown")
        self.cmd("不回 " + ref)
        self.assertEqual(self.latest()["state"], "cancelled")
        self.assertFalse(self.calls)

    def test_robot_target(self):
        with (
            patch.object(self.inbox.sender, "_headers", return_value={}),
            patch("httpx.post") as post,
        ):
            post.return_value.status_code = 200
            post.return_value.json.return_value = {"processQueryKey": "test"}
            with self.store.connect() as db:
                owner, _ = r.binding(self.store, db)
            self.assertTrue(Inbox.notify(self.inbox, owner, "测试"))
            self.assertEqual(post.call_args.kwargs["json"]["userIds"], ["staff"])
            self.assertFalse(Inbox.notify(self.inbox, "other", "测试"))
            post.assert_called_once()

    def test_free_text_rewrites_never_sends(self):
        ref = self.receive()
        self.answer("send", "先看范围。")
        self.cmd(ref + " 暂时不要承诺时间，先问一下范围")
        self.assertFalse(self.calls)
        self.assertEqual(self.latest()["version"], 2)
        self.assertIn("先问一下范围", str(self.flash.call_args))
        self.cmd(token(self.latest()) + " 发送")
        self.assertEqual(len(self.calls), 1)

    def test_model_failure_and_cancellation(self):
        self.flash.side_effect = ValueError()
        ref = self.receive()
        self.assertEqual(self.latest()["state"], "pending")
        self.cmd("发送 " + ref)
        self.assertFalse(self.calls)
        self.cmd("我来处理 " + ref)
        self.assertEqual(self.latest()["state"], "taken")

    def test_notification_only_and_silence(self):
        self.answer("notice", "")
        self.receive()
        self.assertEqual(self.latest()["state"], "notice")
        self.notify.assert_called_once()
        self.answer("silent", "")
        self.receiver._handle_event(dict(self.event, message_id="silent"))
        self.assertEqual(self.latest()["state"], "silent")
        self.notify.assert_called_once()
        self.assertFalse(self.calls)

    def test_preview_without_effects(self):
        self.answer("send")
        res = self.client.post(
            "/ding-inbox/preview", json={"text": "有人吗？", "prompt": "直接回复"}
        )
        self.assertEqual(res.json()["action"], "send")
        self.assertEqual(self.client.get("/ding-inbox").json()["recent"], [])
        self.notify.assert_not_called()
        self.dws.assert_not_called()

    def test_two_pending_with_out_of_order_commands(self):
        ref = self.receive()
        self.receiver._handle_event(dict(self.event, message_id="id2"))
        self.cmd("待确认")
        self.assertIn(ref, self.notify.call_args.args[1])
        self.assertIn("待确认", self.notify.call_args.args[1])
        self.cmd("发送 " + ref)
        self.assertEqual(self.calls[0][7], "id1")
        self.assertEqual(self.latest()["state"], "pending")

    def test_recalled_or_edited(self):
        ref = self.receive()
        self.messages[0]["text"] = "new question"
        self.cmd("发送 " + ref)
        self.assertEqual(self.latest()["state"], "changed")
        self.assertFalse(self.calls)

    def test_unverified_target(self):
        self.answer("send")
        self.messages = []
        self.receive()
        self.assertEqual(self.latest()["state"], "pending")
        self.notify.assert_called_once()
        self.assertFalse(self.calls)

    def test_self_demo_isolated_from_real_transport(self):
        self.cmd("托管测试")
        ref = token(self.latest())
        self.cmd("改稿 " + ref + " 先核对")
        self.cmd("发送 " + token(self.latest()))
        self.assertEqual(self.latest()["state"], "demo_done")
        self.flash.assert_not_called()
        self.dws.assert_not_called()
        self.assertIn("演练成功", self.notify.call_args.args[1])
