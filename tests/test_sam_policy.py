"""Exercise the same desktop API, private selection and dispatch path as the app."""
from copy import deepcopy
from unittest import TestCase
from unittest.mock import patch

import test_loop_intake as intake

from im_bridge.deepseek_provider import DeepSeekProvider, LoopError
from im_bridge.message_router import IncomingMessage
from im_bridge.sam_policy import recheck


class PolicyTests(TestCase):
    send = intake.IntakeTests.send
    restart = intake.IntakeTests.restart

    def setUp(self):
        intake.IntakeTests.setUp(self)
        self.workspace(self.dir)
        self.edit = self.client.get("/sam-routing").json()["edit"]
        self.edit["policy"].update(enabled=True, agents=["writer", "codex"], rules=[
            {"keyword": "代码审查", "target": "writer"}, {"keyword": "审查", "target": "codex"}
        ])
        self.flash.return_value = {"content": "SAM 回复"}

    def workspace(self, path):
        revision = self.client.get("/project-workspace").json()["revision"]
        self.client.put("/project-workspace", json={"path": str(path), "revision": revision}).raise_for_status()

    def save(self):
        saved = self.client.put("/sam-routing", json=self.edit)
        saved.raise_for_status()
        self.edit = saved.json()["edit"]

    def simulate(self, text):
        return self.client.post("/sam-routing/simulate", json=dict(self.edit, entry="desktop", text=text))

    @patch("im_bridge.memory_models.key_store")
    @patch("im_bridge.memory_models._reply", return_value="pro")
    def test_memory_and_dispatch_policies_are_independent(self, reply, vault):
        vault.return_value.read.return_value = "sk-FAKESAMPLE-12034"

        def read(path):
            return self.client.get(path).raise_for_status().json()

        memory = read("/memory-models")
        self.save()
        self.assertEqual(read("/memory-models"), memory)
        dispatch = read("/sam-routing")["edit"]
        memory.pop("key_hint")
        memory["policy"].update(enabled=True, pro="memory-pro", rules="总结用 Pro")
        self.client.put("/memory-models", json=memory).raise_for_status()
        saved = read("/memory-models")
        self.assertEqual(read("/sam-routing")["edit"], dispatch)
        self.assertEqual(self.simulate("代码审查").json()["target"], "方案助手")
        reply.assert_not_called()
        sample = dict(workspace=saved["workspace"], revision=saved["revision"], sample="总结")
        preview = self.client.post("/memory-models/simulate", json=sample)
        self.assertIn("memory-pro", preview.raise_for_status().json()["message"])
        self.assertEqual(read("/sam-routing")["edit"], dispatch)
        self.assertEqual(read("/memory-models"), saved)
        self.http.assert_not_called()
        self.codex.assert_not_called()

    def test_rules_preview_and_execution_use_first_match_with_explicit_override(self):
        decision = self.simulate("代码审查").json()
        self.assertEqual(decision["target"], "方案助手")
        self.assertIn("同时匹配第 2 条", decision["reason"])
        self.http.assert_not_called()
        self.send("代码审查", "old")
        self.http.assert_not_called()
        stale = deepcopy(self.edit)
        self.save()
        self.assertEqual(self.client.put("/sam-routing", json=stale).status_code, 409)
        self.send("请完成代码审查", "fresh")
        self.http.assert_called_once()
        self.send("@codex 请完成代码审查", "named")
        self.codex.assert_called_once()
        self.send("@sam 请完成代码审查", "sam")
        self.send("暂不派单，先讨论代码审查", "hold")
        self.send("解释「代码审查」", "quoted")
        self.send("请记住下次代码审查", "memory")
        self.http.assert_called_once()

    def test_workspace_isolation_and_stale_write(self):
        self.save()
        with intake.tempfile.TemporaryDirectory() as other:
            self.workspace(other)
            self.assertFalse(self.client.get("/sam-routing").json()["edit"]["policy"]["enabled"])
            self.assertEqual(self.client.put("/sam-routing", json=self.edit).status_code, 409)
            self.send("代码审查", "other")
            self.http.assert_not_called()
            self.workspace(self.dir)
            self.send("代码审查", "home")
            self.http.assert_called_once()

    def test_model_must_choose_allowed_candidate_and_sees_preferences(self):
        self.edit["policy"].update(model="deepseek-v4-pro", agents=["writer"], rules=[],
                                   instructions="文档交给方案助手")
        self.save()
        with patch.object(DeepSeekProvider, "json_reply", return_value={"target": "writer"}) as model:
            self.assertEqual(self.simulate("请检查文档").json()["target"], "方案助手")
            self.http.assert_not_called()
            self.send("请检查文档", "document")
            self.http.assert_called_once()
            self.assertEqual(model.call_args.args[0], "deepseek-v4-pro")
            self.assertIn("文档交给方案助手", model.call_args.args[1][-1]["content"])
            model.return_value = {"target": "codex"}
            self.assertEqual(self.simulate("文档").status_code, 409)
            self.codex.assert_not_called()

    def test_admitted_message_uses_original_workspace_policy_after_switch(self):
        from im_bridge.project_workspace import workspace_choice
        self.save()
        msg = IncomingMessage("desktop", "代码审查", "text", self.cid, "local-owner", is_direct=True)
        msg.workspace_snapshot = workspace_choice(self.routes.store)
        with intake.tempfile.TemporaryDirectory() as other:
            self.workspace(other)
            plan = self.routes.loop.route(msg, self.cid, "bound")
            self.assertEqual(plan.item.id, "writer")
            recheck(self.routes, plan.routing_snapshot, plan.item, msg.workspace_snapshot)

    def test_changed_policy_revokes_pending_selection(self):
        self.save()
        msg = IncomingMessage("desktop", "代码审查", "text", self.cid, "local-owner", is_direct=True)
        plan = self.routes.loop.route(msg, self.cid, "admission")
        self.assertEqual(plan.item.id, "writer")
        self.edit["policy"]["enabled"] = False
        self.save()
        with self.assertRaises(LoopError):
            recheck(self.routes, plan.routing_snapshot, plan.item)

    def test_changed_registry_and_invalid_rules(self):
        invalid = deepcopy(self.edit)
        invalid["policy"]["agents"] = ["codex"]
        self.assertEqual(self.client.put("/sam-routing", json=invalid).status_code, 422)
        self.save()
        settings = self.client.get("/desktop-agents").json()
        settings.pop("issues")
        self.client.put("/desktop-agents", json=settings).raise_for_status()
        self.assertTrue(self.client.get("/sam-routing").json()["changed"])
        self.assertEqual(self.simulate("代码审查").status_code, 409)

    def test_unavailable_and_unauthorized_candidate_not_dispatched(self):
        self.save()
        with patch("im_bridge.desktop_agents.DesktopAgents.unavailable",
                   side_effect=lambda item: "不可用" if item.id == "writer" else ""):
            self.assertEqual(self.simulate("代码审查").status_code, 409)
        from im_bridge.entry_permissions import EntryRule
        with patch("im_bridge.entry_permissions.EntryPermissions.current",
                   return_value=EntryRule(allowed=["sam-loop"], default_id="sam-loop")):
            self.assertEqual(self.simulate("代码审查").status_code, 409)
            response = self.client.post(f"/conversations/{self.cid}/messages",
                                        json={"text": "代码审查", "client_message_id": "blocked"})
            self.assertEqual(response.status_code, 409)
        self.http.assert_not_called()

    def test_existing_task_assignment_precedes_keyword(self):
        self.edit["policy"]["fallback_agents"] = ["writer"]
        self.save()
        self.send("/task new 工作空间 / 迭代安排", "task1")
        self.send("这件事以后都交给 Codex", "task2")
        self.send("请完成代码审查", "task3")
        self.http.assert_not_called()
        self.codex.assert_called_once()

    def test_workspace_default_uses_codex_and_respects_entry_overrides(self):
        from im_bridge.entry_permissions import EntryRule
        self.edit = self.client.get("/sam-routing").json()["edit"]
        self.edit["policy"].update(enabled=True, default_agent="codex", agents=["codex"])
        self.save()
        self.assertEqual(self.simulate("检查构建状态").json()["target"], "Codex")
        self.assertEqual(self.send("检查构建状态", "second")["sender_name"], "Codex")
        self.assertEqual(self.send("@writer 检查构建状态", "override")["sender_name"], "方案助手")
        self.assertEqual(self.send("只讨论构建", "hold")["sender_name"], "SAM")
        for target, name in (("sam-loop", "SAM"), ("writer", "方案助手")):
            with patch("im_bridge.entry_permissions.EntryPermissions.current",
                       return_value=EntryRule(allowed=["writer", "sam-loop", "codex"], default_id=target)):
                self.assertEqual(self.simulate("检查构建状态").json()["target"], name)
                self.assertEqual(self.send("检查构建状态", "entry-" + target)["sender_name"], name)
        self.codex.assert_called_once()
        with intake.tempfile.TemporaryDirectory() as other:
            self.workspace(other)
            self.assertEqual(self.send("检查构建状态", "new-space")["sender_name"], "SAM")

    def test_workspace_default_can_only_use_opted_in_account_and_rule_wins(self):
        self.edit["policy"]["default_agent"] = "other"
        self.assertEqual(self.client.put("/sam-routing", json=self.edit).status_code, 422)
        self.edit["policy"]["default_agent"] = "codex"
        self.save()
        self.assertEqual(self.simulate("代码审查").json()["target"], "方案助手")
        self.send("代码审查", "rule")
        self.http.assert_called_once()
        self.edit["policy"]["enabled"] = False
        self.save()
        self.assertEqual(self.simulate("测试").json()["target"], "SAM")
        self.send("测试", "off")
        self.codex.assert_not_called()

    def enable_backups(self, *, disabled=False):
        settings = self.client.get("/desktop-agents").json()
        settings.pop("issues")
        settings["agents"].append({"id": "backup", "model": "mock", "name": "备用助手", "alias": "backup", "kind": "http", "url": "http://127.0.0.1:8181/chat"})
        writer = next(item for item in settings["agents"] if item["id"] == "writer")
        writer.update(key_env="SAM_TEST_MISSING_CREDENTIAL", enabled=not disabled)
        self.client.put("/desktop-agents", json=settings).raise_for_status()
        self.edit["registry"] = self.client.get("/sam-routing").json()["edit"]["registry"]
        self.edit["policy"].update(agents=["writer", "codex", "backup"], fallback_agents=["backup", "codex"])
        self.save()

    def test_fallback_order_and_first_available_match_simulation(self):
        self.enable_backups()
        trial = self.simulate("代码审查").json()
        self.assertEqual(trial["target"], "备用助手")
        self.assertIn("第 1 位备用", trial["reason"])
        self.assertIn("凭据", trial["reason"])
        self.assertEqual(self.simulate("@writer 代码审查").status_code, 409)
        explicit = self.client.post(f"/conversations/{self.cid}/messages",
                                    json={"text": "@writer 代码审查", "client_message_id": "explicit"})
        self.assertEqual(explicit.status_code, 409)
        self.codex.assert_not_called()
        self.assertEqual(self.send("代码审查", "fallback")["sender_name"], "备用助手")
        self.http.assert_called_once()
        self.codex.assert_not_called()
        self.edit["policy"]["fallback_agents"].reverse()
        self.save()
        self.assertEqual(self.simulate("代码审查").json()["target"], "Codex")
        self.assertEqual(self.send("代码审查", "changed")["sender_name"], "Codex")

    def test_fallback_handles_old_settings_and_invalid_order(self):
        del self.edit["policy"]["fallback_agents"]
        self.save()
        self.assertEqual(self.edit["policy"]["fallback_agents"], [])
        for invalid in [["writer", "writer"], ["absent"], ["sam-loop"]]:
            self.edit["policy"]["fallback_agents"] = invalid
            self.assertEqual(self.client.put("/sam-routing", json=self.edit).status_code, 422)
            self.assertEqual(self.simulate("代码审查").status_code, 422)

    def test_unavailable_default_with_model_is_a_preference_only(self):
        self.enable_backups()
        self.edit["policy"].update(default_agent="writer", rules=[])
        self.save()
        self.assertEqual(self.simulate("检查以上文档").json()["target"], "备用助手")
        self.edit["policy"]["model"] = "deepseek-flash"
        self.save()
        with patch.object(DeepSeekProvider, "json_reply", return_value={"target": ""}) as model:
            self.assertEqual(self.simulate("检查以上文档").json()["target"], "SAM")
            self.assertIn('"未指定专业职责时的首选执行者": "backup"', model.call_args.args[1][-1]["content"])
            model.return_value = {"target": "writer"}
            self.assertEqual(self.simulate("检查以上文档").status_code, 409)
            model.return_value = {"target": "backup"}
            self.assertIn("备用", self.simulate("检查以上文档").json()["reason"])
        self.codex.assert_not_called()

    def test_fallback_never_overrides_primary_disabled_or_explicit(self):
        self.enable_backups(disabled=True)
        for prompt in ("代码审查", "@writer 代码审查"):
            self.assertEqual(self.simulate(prompt).status_code, 409)
            result = self.client.post(f"/conversations/{self.cid}/messages",
                                      json={"text": prompt, "client_message_id": "deny" + str(len(prompt))})
            self.assertEqual(result.status_code, 409)
        self.codex.assert_not_called()
        self.http.assert_not_called()

    def test_fallback_skips_unapproved_accounts_and_models(self):
        from im_bridge.entry_permissions import EntryRule, ModelRule
        self.enable_backups()
        rule = EntryRule(default_id="sam-loop", allowed=["sam-loop", "codex", "backup"])
        with patch("im_bridge.entry_permissions.EntryPermissions.current", return_value=rule):
            self.assertEqual(self.simulate("代码审查").status_code, 409)
            rule.allowed = ["sam-loop", "writer", "codex"]
            trial = self.simulate("代码审查").json()
            self.assertEqual(trial["target"], "Codex")
            self.assertIn("第 2 位备用", trial["reason"])
            rule.models["codex"] = ModelRule(default="blocked", allowed=["allowed"])
            self.assertEqual(self.simulate("代码审查").status_code, 409)
        self.codex.assert_not_called()

    def test_fallback_rechecks_entry_revision_before_delivery(self):
        self.enable_backups()
        msg = IncomingMessage("desktop", "代码审查", "text", self.cid, "local-owner", is_direct=True)
        plan = self.routes.loop.route(msg, self.cid, "queued")
        self.assertEqual(plan.item.id, "backup")
        with self.routes.store.connect() as db:
            db.execute("INSERT INTO entry_agent_permissions VALUES('desktop', 1, NULL)")
        with self.assertRaises(LoopError):
            self.routes.loop.respond(plan, msg, self.cid, "queued")
        self.codex.assert_not_called()

    def test_fallback_does_not_retry_after_dispatch(self):
        self.edit["policy"]["fallback_agents"] = ["codex"]
        self.save()
        self.http.return_value = intake.AgentResult(False, error="timeout")
        result = self.send("代码审查", "unknown")
        self.assertEqual(result["status"], "failed")
        self.http.assert_called_once()
        self.codex.assert_not_called()

    def test_codex_preflight_uses_selected_home_and_rejects_unknown_status(self):
        import subprocess

        self.enable_backups()
        probe = self.dir / "codex"
        probe.write_text("""#!/bin/sh
[ "$*" = "login status" ] || exit 2
[ "$CODEX_HOME" = "$CODEX_SQLITE_HOME" ] || exit 3
case "$CODEX_HOME" in
  */first) echo 'Not logged in' >&2; exit 1 ;;
  */second) exit 0 ;;
  *) echo 'unknown account' >&2; exit 1 ;;
esac
""")
        probe.chmod(0o700)
        self.cfg.codex.cli_command = str(probe)
        self.cfg.codex.cli_env["CODEX_HOME"] = str(self.dir / "first")
        self.edit["policy"].update(default_agent="codex", rules=[])
        self.save()
        result = self.simulate("检查构建").json()
        self.assertIn("target", result)
        self.assertEqual(result["target"], "备用助手")
        self.assertIn("账号未登录", result["reason"])
        self.assertEqual(self.send("检查构建", "signed-out")["sender_name"], "备用助手")
        self.http.assert_called_once()
        self.cfg.codex.cli_env["CODEX_HOME"] = str(self.dir / "other")
        response = self.simulate("检查构建")
        self.assertEqual(response.status_code, 409)
        self.assertNotIn("unknown account", response.text)
        with patch("im_bridge.sam_policy.subprocess.run", side_effect=subprocess.TimeoutExpired("fixture", 2)) as run:
            self.assertEqual(self.simulate("检查构建").status_code, 409)
            self.assertLessEqual(run.call_args.kwargs["timeout"], 2)
            run.assert_called_once()
        self.http.assert_called_once()

    def test_stream_policy_requires_current_bot_corp_and_owner(self):
        self.save()
        self.cfg.dingtalk.mode = "stream"
        self.cfg.dingtalk.robot_code = "bot"
        user = {"id": "owner", "corp_id": "corp", "task_owner": "yes"}
        access = dict(direct_mode="allowlist", group_mode="deny", users=[user], groups=[])
        self.routes.store.save_policy("dingtalk", access)
        msg = IncomingMessage("dingtalk", "代码审查", "text", self.cid, "owner", is_direct=True,
                              bot_instance="bot", sender_corp_id="other")
        route = self.routes.loop.route
        self.assertIsNone(route(msg, self.cid, "other").routing_snapshot)
        msg.sender_corp_id = "corp"
        plan = route(msg, self.cid, "allowed")
        self.assertEqual(plan.item.id, "writer")
        self.assertTrue(plan.routing_snapshot)
        user.pop("task_owner")
        self.routes.store.save_policy("dingtalk", access)
        with self.assertRaises(LoopError):
            self.routes.loop.respond(plan, msg, self.cid, "allowed")
        self.http.assert_not_called()
