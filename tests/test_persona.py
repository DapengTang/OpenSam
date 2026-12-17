import json
import unittest
from unittest.mock import Mock, patch

import test_group_context as groups
import test_loop_intake as intake

from im_bridge.config_loader import PersonalReplyRule
from im_bridge.deepseek_provider import DeepSeekProvider
from im_bridge.message_router import IncomingMessage
from im_bridge.reception_dispatcher import dispatch_reply


class PersonaTests(unittest.TestCase):
    setUp = groups.GroupTests.setUp
    restart = intake.IntakeTests.restart
    send = intake.IntakeTests.send

    def test_live_version(self):
        draft = self.client.get("/persona").json()
        draft["profile"]["style"] = "只写一句测试"
        draft["profile"]["agents"] = {"writer": "优先给例子"}
        saved = self.client.put("/persona", json=draft).json()
        self.assertEqual(saved["revision"], 1)
        self.assertEqual(self.client.put("/persona", json=draft).status_code, 409)
        self.flash.return_value = {"content": "收到"}
        self.send("发布日期定在周一", "one")
        self.send("帮忙捋一捋前面聊了啥", "two")
        messages = str(self.flash.call_args)
        self.assertIn("只写一句测试", messages)
        self.assertIn("发布日期定在周一", messages)
        self.send("@writer 分析首页布局", "three")
        self.assertIn("优先给例子", str(self.http.call_args))
        saved["profile"] = saved["defaults"]
        self.client.put("/persona", json=saved).raise_for_status()
        self.assertEqual(
            self.client.get("/persona?revision=1").json()["profile"], draft["profile"]
        )
        self.assertEqual(
            self.client.get("/persona").json()["profile"], saved["defaults"]
        )

    def test_retention_and_credentials(self):
        draft = self.client.get("/persona").json()
        draft["profile"]["style"] = "sk-" + "x" * 16
        self.assertEqual(self.client.put("/persona", json=draft).status_code, 422)
        for i in range(21):
            draft["profile"]["style"] = str(i)
            draft = self.client.put("/persona", json=draft).json()
        self.assertEqual(draft["versions"], list(range(21, 1, -1)))
        self.assertEqual(self.client.get("/persona?revision=1").status_code, 404)
        self.assertEqual(
            self.client.get("/persona?revision=2").json()["profile"]["style"], "1"
        )

    def test_no_ack_for_silent_personal_turn(self):
        from im_bridge.personal_reply_bot import AT_EVENT, PersonalReplyBot

        rule = PersonalReplyRule(
            "group", "group", "corp:owner", "owner", "本人", "open-owner"
        )
        self.cfg.dingtalk.personal_reply_rules = [rule]
        bot = PersonalReplyBot(self.cfg.dingtalk, self.router, str(self.dir), [rule])
        bot._dws_run = Mock()
        bot._acknowledge = Mock()
        bot._verify_owner = Mock()
        self.flash.return_value = {"content": '{"action":"silent"}'}
        bot._handle_event(
            {
                "type": AT_EVENT,
                "conversation_id": "group",
                "sender_open_dingtalk_id": "friend",
                "message_id": "quiet",
                "sender": "群友",
                "content": "@本人 好的",
            }
        )
        self.flash.assert_called_once()
        bot._acknowledge.assert_not_called()
        bot._dws_run.assert_not_called()

    def test_local_inventory_without_model(self):
        (self.dir / "one" / ".git").mkdir(parents=True)
        (self.dir / "notes.md").write_text("项目甲、项目乙")
        result = self.send("工作空间里有哪些项目", "local")
        self.assertIn("1 个 Git", str(result))
        self.assertNotIn("项目甲", str(result))
        self.flash.assert_not_called()

    def test_inventory_skips_restricted_subtrees(self):
        (self.dir / "ordinary" / ".git").mkdir(parents=True)
        (self.dir / "credentials" / "hidden-repository" / ".git").mkdir(parents=True)
        result = str(self.send("工作空间里有哪些项目", "restricted"))
        self.assertIn("1 个 Git", result)
        self.assertIn("ordinary", result)
        self.assertNotIn("hidden-repository", result)
        self.assertIn("清单可能不完整", result)

    def test_preview(self):
        self.flash.return_value = {"content": '{"action":"silent"}'}
        draft = {
            "profile": {},
            "scene": "代本人回复",
            "history": "前面聊过",
            "question": "知道了",
        }
        self.assertEqual(
            self.client.post("/persona/preview", json=draft).json()["text"],
            "本轮保持沉默",
        )
        self.assertIn("前面聊过", str(self.flash.call_args))
        self.assertNotIn("tools", self.flash.call_args.kwargs)
        self.assertEqual(self.client.get("/persona").json()["revision"], 0)
        self.codex.assert_not_called()
        self.http.assert_not_called()

    def test_cross_member(self):
        groups.GroupTests.send(self, "讲个笑话", "first")
        with patch.object(DeepSeekProvider, "json_reply", return_value={"index": 0}):
            prompt, _ = groups.GroupTests.send(self, "压缩成二十字以内", "second", "B")
            self.assertIn("第一个故事", prompt)
        with patch.object(DeepSeekProvider, "json_reply", return_value={"index": -1}):
            prompt, _ = groups.GroupTests.send(self, "水的沸点是多少", "third", "C")
            self.assertNotIn("第一个故事", prompt)

    def test_personal_retry_outcome_and_duplicate_event(self):
        from im_bridge.personal_reply_bot import AT_EVENT, PersonalReplyBot

        rule = PersonalReplyRule("group", "group", "corp:owner", "owner", "本人", "open-owner")
        self.cfg.dingtalk.personal_reply_rules = [rule]
        self.router.channel_status = Mock()
        bot = PersonalReplyBot(self.cfg.dingtalk, self.router, str(self.dir), [rule])
        bot._verify_owner = Mock()
        bot._dws_run = Mock(return_value=(0, '{"success":true}', ""))
        event = dict(type=AT_EVENT, conversation_id="group", message_id="one",
                     sender_open_dingtalk_id="friend", content="哪个页面？")
        draft = {"content": '{"action":"reply","personal_claim":false,"text":"设置页"}'}
        self.flash.side_effect = [{"content": ""}, draft, {"content": "oops"}, {"content": '{"safe":true}'}]
        bot._handle_event(event)
        bot._handle_event(event)
        self.assertEqual(self.flash.call_count, 4)
        bot._dws_run.assert_called_once()
        self.assertIn("+messages-reply", bot._dws_run.call_args.args[0])
        self.router.channel_status.activity.assert_not_called()
        self.flash.side_effect = [draft, {"content": ""}, {"content": "[]"}]
        bot._handle_event(dict(event, message_id="two"))
        bot._dws_run.assert_called_once()
        self.router.channel_status.activity.assert_called_once_with(bot.status_key, result="reply_failed")

    def test_personal_no_send(self):
        rule = PersonalReplyRule(
            "group", "group", "corp:owner", "owner", "本人", "open-owner"
        )
        self.cfg.dingtalk.personal_reply_rules = [rule]
        sent = Mock()
        for i, result in enumerate(
            [
                {"action": "silent"},
                {"action": "reply", "personal_claim": True, "text": "我最近很忙"},
                {"action": "reply", "personal_claim": False, "text": "谢谢关心"},
            ]
        ):
            msg = IncomingMessage(
                "dingtalk",
                "你最近很忙吧",
                "text",
                "group",
                "friend",
                platform_msg_id=f"p{i}",
                bot_instance=rule.bot_instance,
                raw={"type": "user_im_message_receive_at"},
            )
            self.flash.side_effect = [
                {"content": json.dumps(result)},
                {"content": '{"safe":true}'},
            ]
            dispatch_reply(self.router, msg, sent)
            self.assertEqual(sent.call_count, int(i == 2))
        self.assertEqual(sent.call_args.args[0].text, "谢谢关心")

    def test_inventory(self):
        (self.dir / "one" / ".git").mkdir(parents=True)
        self.flash.return_value = intake.action("project_inventory")
        result = self.send("当前工作区能发现几个库", "fresh")
        self.assertIn("1 个 Git", str(result))

    def test_current_document(self):
        file = self.dir / "README.md"
        for i in range(2):
            file.write_text("当前资料" + str(i))
            self.flash.side_effect = [
                intake.action("project_readme"),
                {"content": "概述"},
            ]
            result = self.send("介绍当前项目文档", "doc" + str(i))
            self.assertIn("概述", str(result))
            self.assertIn("当前资料" + str(i), str(self.flash.call_args))
        file.unlink()
        file.symlink_to(self.dir / "sessions.db")
        self.flash.side_effect = [intake.action("project_readme")]
        self.assertIn("安全读取", str(self.send("根据 README 解释用途", "link")))

    def test_changed_document_is_not_returned(self):
        file = self.dir / "README.md"
        file.write_text("旧的资料")

        def answer(*args, **kwargs):
            if kwargs.get("tools"):
                return intake.action("project_readme")
            file.write_text("新的资料")
            return {"content": "根据旧资料生成的内容"}

        self.flash.side_effect = answer
        result = str(self.send("说明当前项目文档", "race"))
        self.assertIn("资料已变化", result)
        self.assertNotIn("根据旧资料生成的内容", result)

    def test_group_cannot_read_project_files(self):
        (self.dir / "README.md").write_text("仅限本人读取的项目资料")
        self.flash.return_value = intake.action("project_readme")
        with patch("im_bridge.workspace_facts.project_readme") as read:
            msg = IncomingMessage(
                "feishu", "今天天气", "text", "team", "member", platform_msg_id="forbid"
            )
            dispatch_reply(self.router, msg, Mock())
            read.assert_not_called()
        self.assertNotIn("仅限本人读取的项目资料", str(self.flash.call_args_list))

    def test_repeated_question_checked_before_sending(self):
        ask = intake.action("ask_clarification", question="哪个页面？")
        self.flash.side_effect = [
            ask,
            ask,
            intake.action("finish_clarification", answer="已明确是首页。"),
        ]
        self.assertIn("哪个页面", self.send("优化一下", "ask")["text"])
        self.assertIn("已明确", self.send("首页", "reply")["text"])
        self.assertIn("未发送", str(self.flash.call_args))

    def test_independent_review(self):
        self.flash.side_effect = [
            {
                "content": '{"action":"reply","personal_claim":false,"text":"最近忙着开会"}'
            },
            {"content": '{"safe":false}'},
        ]
        draft = {"profile": {}, "scene": "代本人回复", "question": "你是不是很忙"}
        self.assertEqual(
            self.client.post("/persona/preview", json=draft).json()["text"],
            "本轮保持沉默",
        )
        self.assertNotIn("你是不是很忙", str(self.flash.call_args))

    def test_public_silence(self):
        self.flash.return_value = {"content": "[[SILENT]]"}
        msg = IncomingMessage(
            "feishu", "谢谢", "text", "team", "member", platform_msg_id="quiet"
        )
        sent = Mock()
        dispatch_reply(self.router, msg, sent)
        sent.assert_not_called()
