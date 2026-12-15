"""End-to-end reply edits with both topic and business routing enabled."""
from unittest import TestCase
from unittest.mock import patch

import test_business_routing as business
from im_bridge.agent_base import AgentResult
from im_bridge.answer_followup import intent
from im_bridge.business_routing import ASK_SCOPE
from im_bridge.deepseek_provider import DeepSeekProvider
from im_bridge.message_router import IncomingMessage
from im_bridge.reply_delivery import deliver_reply
from im_bridge.task_routing import TaskRouter, task_project


class AnswerTests(TestCase):
    restart = business.BusinessRoutingTests.restart
    save = business.BusinessRoutingTests.save
    send = business.BusinessRoutingTests.send

    def setUp(self):
        business.BusinessRoutingTests.setUp(self)
        self.cfg.agent.topic_routing = True
        self.edit["policy"]["model"] = "deepseek-flash"
        self.save()
        self.restart()
        self.classify = self.enterContext(patch.object(DeepSeekProvider, "json_reply",
                                                       return_value={"choice": 0, "kind": "clarify"}))
        self.http.return_value = AgentResult(True, text="第一项是排班，第二项是推荐。" * 115)
        self.flash.return_value = {"content": "两项工作是排班和推荐。"}

    def msg(self, text, key, actor="owner", ref="", corp="corp", group=False):
        return IncomingMessage("dingtalk", text, "text", "team", actor, bot_instance="bot", is_direct=not group,
                               platform_msg_id=key, sender_corp_id=corp, reply_to_msg_id=ref,
                               parts=[{"type": "text", "text": text}])

    def ask(self, *args, **kwargs):
        return self.router.process(self.msg(*args, **kwargs))

    def test_reproduce_multiple_tasks_summary_restart_then_review(self):
        cid = self.routes.store.conversation_id(self.msg("a", "a"))
        with self.routes.store.connect() as db:
            for n in range(3):
                TaskRouter.create(db, cid, "owner", f"alpha{n}", "其他任务", [], task_project(db, None))
        reply = self.ask("可以看看现在又哪些项目吗", "list")
        self.assertIn("排班", reply.text)
        self.restart()
        self.classify.reset_mock()
        self.assertTrue(self.ask("文档我看不到，给我一个简短的总结", "summary").inline_only)
        self.assertIn(reply.text, str(self.flash.call_args))
        self.assertNotIn("tools", self.flash.call_args.kwargs)
        self.flash.return_value = {"content": "建议先确定交付时间。"}
        self.assertTrue(self.ask("你说呢", "review").inline_only)
        self.assertIn("两项工作是排班和推荐", str(self.flash.call_args))
        self.classify.assert_not_called()
        self.http.assert_called_once()
        self.codex.assert_not_called()
        with self.routes.store.connect() as db:
            self.assertEqual(db.execute("SELECT count(*) FROM sam_tasks").fetchone()[0], 3)
            self.assertEqual(db.execute("SELECT count(*) FROM sam_business_pending").fetchone()[0], 0)

    def test_previous_release_stale_clarifications(self):
        self.ask("甲方 项目排期", "first")
        with patch("im_bridge.answer_followup.route", return_value=None):
            self.assertEqual(self.ask("给我一个简短的总结", "old1").text, ASK_SCOPE)
            self.assertEqual(self.ask("你说呢", "old2").text, ASK_SCOPE)
        self.assertTrue(self.ask("再短一点", "now").inline_only)
        self.assertIn("排班", str(self.flash.call_args))

    def test_conversational_lead_in_after_two_bad_clarifications(self):
        self.ask("甲方 项目排期", "first")
        with patch("im_bridge.answer_followup.route", return_value=None):
            self.assertEqual(self.ask("帮我看看上一条在说啥", "old1").text, ASK_SCOPE)
            self.assertEqual(self.ask("你说呢", "old2").text, ASK_SCOPE)
        self.assertTrue(self.ask("帮我看看，这个文件打不开，给我一个简短的总结", "now").inline_only)
        self.assertIn("排班", str(self.flash.call_args))
        self.http.assert_called_once()

    def test_semantic_edit_classifies_only_question(self):
        self.ask("甲方 项目排期", "first")
        self.classify.reset_mock()
        self.classify.return_value = {"edit": "summary"}
        self.assertTrue(self.ask("帮我看看上一条到底在说啥", "now").inline_only)
        self.assertNotIn("排班", str(self.classify.call_args))
        self.assertIn("排班", str(self.flash.call_args))
        self.assertNotIn("tools", self.flash.call_args.kwargs)
        self.http.assert_called_once()
        self.codex.assert_not_called()

    def test_inline_redelivery_no_model(self):
        earlier = self.ask("目前有哪些项目？", "list")
        self.flash.reset_mock()
        reply = self.ask("文档打不开，直接发正文", "again")
        self.assertTrue(reply.inline_only)
        self.flash.assert_not_called()
        self.http.assert_called_once()
        sent = []
        deliver_reply(reply, sent.append, self.fail, byte_limit=512)
        self.assertEqual("".join(sent[:-1]), earlier.text)
        self.assertTrue(all(len(part.encode()) <= 512 for part in sent))

    def test_reference_wrong_actor_wrong_corp_or_workspace(self):
        self.ask("项目清单", "list")
        self.flash.reset_mock()
        for i, args in enumerate([dict(ref="unknown"), dict(actor="other", ref="list"), dict(corp="other")]):
            self.assertFalse(self.ask("总结一下", f"x{i}", **args).inline_only)
        other = self.dir / "another"
        other.mkdir()
        revision = self.client.get("/project-workspace").json()["revision"]
        self.client.put("/project-workspace", json=dict(path=str(other), revision=revision)).raise_for_status()
        self.assertFalse(self.ask("总结一下", "different", ref="list").inline_only)
        self.flash.assert_not_called()

    def test_reference_wins_and_commands_remain_separate(self):
        self.ask("项目清单", "list")
        self.http.return_value = AgentResult(True, text="另一项材料")
        self.ask("请介绍项目架构", "other")
        self.assertTrue(self.ask("总结一下", "short", ref="list").inline_only)
        self.assertNotIn("另一项材料", str(self.flash.call_args))
        self.assertIn("排班", str(self.flash.call_args))
        self.assertIn("生产环境", self.ask("订单 12345678 支付失败", "incident").text)
        self.ask("测试", "env")
        self.assertIn("支付失败", str(self.http.call_args))

    def test_summary_cannot_call_tools(self):
        self.ask("项目清单", "list")
        self.flash.return_value = {"tool_calls": [{"name": "dispatch_task"}]}
        self.assertEqual(self.ask("总结一下", "sum").status, "failed")
        self.http.assert_called_once()
        self.codex.assert_not_called()

    def test_workspace_changes_while_summarizing(self):
        self.ask("项目清单", "list")
        other = self.dir / "move"
        other.mkdir()

        def switch(*args, **kwargs):
            revision = self.client.get("/project-workspace").json()["revision"]
            self.client.put("/project-workspace", json=dict(path=str(other), revision=revision)).raise_for_status()
            return {"content": "不应回投"}

        self.flash.side_effect = switch
        out = self.ask("给我一个简短的总结", "short")
        self.assertEqual(out.status, "failed")
        self.assertNotIn("不应回投", out.text)

    def test_feishu_private_summary(self):
        def ask(text, key):
            return self.router.process(IncomingMessage("feishu", text, "text", "dm", "A",
                                                       is_direct=True, platform_msg_id=key))
        ask("@deepseek 列出项目", "first")
        self.assertTrue(ask("总结一下", "second").inline_only)
        self.assertIn("排班", str(self.flash.call_args))
        self.http.assert_called_once()

    def test_desktop(self):
        self.send("当前有哪些项目", "list")
        self.send("再短一点", "short")
        self.assertIn("排班", str(self.flash.call_args))
        self.http.assert_called_once()

    def test_phrases(self):
        for body in ("太长了", "总结一下", "给我一个简短的总结", "把刚才的回复精简一下", "再短一点"):
            self.assertEqual(intent(body), "summary", body)
        for body in ("改成正文", "把上一条直接发正文", "我看不到文档", "文档我看不到", "你直接发给我", "发正文", "附件打不开，直接发我文字版"):
            self.assertEqual(intent(body), "plain", body)
        for body in ("总结项目现状", "总结一下今天的工作", "/task new A / 报告", "生产", "@codex 总结一下", "总结并执行删除"):
            self.assertFalse(intent(body), body)
