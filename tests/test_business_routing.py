"""Use fixture agents exclusively. No external services or real group messages."""
from unittest import TestCase
from unittest.mock import patch

import test_loop_intake as intake

from im_bridge.business_routing import ASK_ENV, ASK_DETAIL, CODEX, HARNESS, decide
from im_bridge.deepseek_provider import LoopError
from im_bridge.message_router import IncomingMessage


class BusinessRoutingTests(TestCase):
    def setUp(self):
        intake.IntakeTests.setUp(self)
        revision = self.client.get("/project-workspace").json()["revision"]
        self.client.put("/project-workspace", json=dict(path=str(self.dir), revision=revision)).raise_for_status()
        settings = self.client.get("/desktop-agents").json()
        settings.pop("issues")
        settings["agents"][-1].update(id=HARNESS, name="DeepSeek Harness", alias="deepseek")
        self.client.put("/desktop-agents", json=settings).raise_for_status()
        self.edit = self.client.get("/sam-routing").json()["edit"]
        self.edit["policy"].update(enabled=True, business_routing=True, group_routing=True,
                                   agents=[CODEX, HARNESS], default_agent=HARNESS)
        self.save()
        self.cfg.dingtalk.mode = "stream"
        self.cfg.dingtalk.robot_code = "bot"
        self.policy = dict(group_mode="allowlist", groups=[{"id":"team"}], direct_mode="allowlist",
                           users=[dict(id="owner", corp_id="corp", task_owner="yes")])
        self.routes.store.save_policy("dingtalk", self.policy)
        self.flash.return_value = {"content": "普通问答"}

    restart = intake.IntakeTests.restart
    send = intake.IntakeTests.send

    def save(self):
        self.edit = self.client.put("/sam-routing", json=self.edit).raise_for_status().json()["edit"]

    def route(self, text, key, actor="owner", direct=False):
        msg = IncomingMessage("dingtalk", text, "text", "team", actor, is_direct=direct,
                              bot_instance="bot", sender_corp_id="corp", platform_msg_id=key)
        return msg, self.routes.loop.route(msg, self.cid, key)

    def test_group_clarification_then_dispatch(self):
        for i, env in enumerate(["生产", "测试"]):
            text = f"任务号 1234567{i} 商家为什么拒绝报名"
            msg, plan = self.route(text, f"ask{i}")
            self.assertEqual(plan.mode, "clarify")
            self.assertEqual(plan.prompt, ASK_ENV)
            self.assertEqual(self.route("生产", f"other{i}", "other")[1].mode, "clarify")
            msg, plan = self.route(env, f"answer{i}")
            self.assertEqual(plan.item.id, [CODEX, HARNESS][i])
            self.assertIn(text, plan.prompt)
            self.routes.loop.respond(plan, msg, self.cid, f"answer{i}")
        self.http.assert_called_once()
        self.codex.assert_called_once()

    def test_routing_and_simulation(self):
        for i, (body, target) in enumerate([
            ("生产环境的审核规则是什么", HARNESS), ("怎么排查生产接口超时", HARNESS),
            ("测试环境订单服务报错", HARNESS), ("项目的支付模块怎么实现", HARNESS),
            ("线上订单 567891 支付失败，帮忙定位", CODEX),
        ]):
            with self.subTest(body=body):
                msg, plan = self.route(body, f"case{i}")
                self.assertEqual(plan.item.id, target)
                sim = self.client.post("/sam-routing/simulate", json=dict(self.edit, entry="dingtalk_group", text=body))
                self.assertEqual(sim.raise_for_status().json()["target"], plan.item.name)
        self.assertEqual(self.route("生产接口报错", "dm", direct=True)[1].item.id, CODEX)
        self.send("梳理项目架构", "desktop")
        self.http.assert_called_once()
        self.codex.assert_not_called()

    def test_revoked_access_and_opt_out(self):
        msg, plan = self.route("生产订单 1234567 异常", "prod")
        self.routes.store.save_policy("dingtalk", dict(self.policy, group_mode="deny"))
        with self.assertRaises(LoopError):
            self.routes.loop.respond(plan, msg, self.cid, "prod")
        self.routes.store.save_policy("dingtalk", self.policy)
        self.edit["policy"]["group_routing"] = False
        self.save()
        self.assertIsNone(self.route("生产订单 1234567 异常", "off")[1].routing_snapshot)
        self.codex.assert_not_called()

    def test_protections_and_ambiguity(self):
        self.assertEqual(self.route("@codex 介绍项目", "named")[1].item.id, CODEX)
        self.assertEqual(self.route("请不要转交，介绍项目", "hold")[1].item.kind, "loop")
        self.assertEqual(self.route("生产环境出问题了", "short")[1].prompt, ASK_DETAIL)
        self.route("取消", "cancel")
        self.assertEqual(self.route("生产", "empty")[1].mode, "clarify")
        self.assertEqual(decide("测试和生产订单 1234567 报错").question, ASK_ENV)
        self.assertEqual(decide("不是生产环境，订单 1234567 报错").question, ASK_ENV)
        with patch("im_bridge.desktop_agents.DesktopAgents.unavailable", return_value="不可用"):
            with self.assertRaises(LoopError):
                self.route("生产环境订单服务报错", "unavailable")
        self.http.assert_not_called()
        self.codex.assert_not_called()


    def test_clarification_context_and_cancellation(self):
        self.assertEqual(self.route("线上出问题了", "start")[1].prompt, ASK_DETAIL)
        answer = self.route("订单 12345678 支付失败", "details")[1]
        self.assertEqual(answer.item.id, CODEX)
        self.assertIn("线上", answer.prompt)
        self.assertEqual(self.route("任务 12345678 审核失败", "new")[1].prompt, ASK_ENV)
        self.route("取消", "end")
        self.assertIsNone(self.route("生产", "later")[1].routing_snapshot)

    def test_intent_model_cannot_choose_production_without_confirmation(self):
        self.edit["policy"]["model"] = "deepseek-flash"
        self.save()
        with patch.object(self.routes.loop.provider, "json_reply", return_value={"kind":"incident"}) as model:
            self.assertEqual(self.route("帮忙看下订单 987654 的状态", "ambiguous")[1].prompt, ASK_ENV)
            model.return_value = {"kind":"request"}
            self.assertEqual(self.route("梳理服务调用关系", "consult")[1].item.id, HARNESS)
            model.return_value = {"kind":"chat"}
            self.assertTrue(self.route("你好", "greeting")[1].sam_only)
        self.codex.assert_not_called()

    def test_permission_and_policy_guards(self):
        from im_bridge.entry_permissions import EntryRule
        rule = EntryRule(allowed=["sam-loop", HARNESS], default_id="sam-loop")
        with patch("im_bridge.entry_permissions.EntryPermissions.current", return_value=rule):
            with self.assertRaises(LoopError):
                self.route("生产订单 1234567 支付失败", "denied")
        msg, plan = self.route("测试订单 1234567 报错", "before")
        self.save()
        with self.assertRaises(LoopError):
            self.routes.loop.respond(plan, msg, self.cid, "before")
        self.http.assert_not_called()
        self.codex.assert_not_called()
