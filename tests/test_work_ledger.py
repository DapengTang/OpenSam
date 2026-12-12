from unittest import TestCase
from unittest.mock import patch

import test_loop_intake as intake

from im_bridge.agent_base import AgentResult
from im_bridge.work_ledger import process_one


class WorkTests(TestCase):
    send = intake.IntakeTests.send
    restart = intake.IntakeTests.restart

    def setUp(self):
        intake.IntakeTests.setUp(self)
        self.store = self.routes.store
        self.a, self.b = self.dir / "a", self.dir / "b"
        self.a.mkdir()
        self.b.mkdir()
        self.choose(self.a)
        self.flash.return_value = {"content": "收到本机问题"}

    def choose(self, folder):
        old = self.client.get("/project-workspace").json()
        r = self.client.put("/project-workspace", json=dict(old, path=str(folder)))
        r.raise_for_status()
        self.rev = r.json()["revision"]

    def ledger(self):
        return self.client.get("/work-ledger").raise_for_status().json()

    def change(self, action, note=None, **extra):
        data = {"action": action, "revision": self.rev}
        if note:
            data.update(id=note["id"], version=note["revision"])
            if action in {"grant", "regrant"}:
                data["grant_token"] = note["grant_token"]
        return self.client.post("/work-ledger", json=dict(data, **extra))

    def board(self):
        return self.client.get("/work-board").raise_for_status().json()["tasks"]

    def move(self, action, task=None, **extra):
        data = {"action": action, "revision": self.rev}
        if task:
            data.update(id=task["id"], version=task["version"])
        return self.client.post("/work-board", json=dict(data, **extra))

    def test_note_authority_and_sam_context(self):
        self.assertEqual(
            self.change("submit", body="api_key=should-never-appear").status_code, 422
        )
        self.change("submit", body="蓝色雨伞").raise_for_status()
        note = self.ledger()["notes"][0]
        self.send("哈喽", "1")
        self.assertNotIn("蓝色雨伞", str(self.flash.call_args))
        self.change("approve", note).raise_for_status()
        self.assertEqual(self.change("approve", note).status_code, 409)
        self.send("继续聊聊", "2")
        self.assertIn("蓝色雨伞", str(self.flash.call_args))
        self.choose(self.b)
        self.assertFalse(self.ledger()["notes"])
        self.send("你好呀", "3")
        self.assertNotIn("蓝色雨伞", str(self.flash.call_args))
        self.assertNotIn("哈喽", str(self.flash.call_args))
        self.assertEqual(self.change("delete", note).status_code, 409)
        self.choose(self.a)
        self.change("edit", self.ledger()["notes"][0], body="蓝色").raise_for_status()
        note = self.ledger()["notes"][0]
        self.assertFalse(note["approved"])
        self.assertEqual(note["history"][0]["body"], "蓝色雨伞")
        self.change("delete", note).raise_for_status()
        self.assertFalse(self.ledger()["notes"])
        with self.store.connect() as db:
            self.assertEqual(
                db.execute("SELECT COUNT(*) FROM work_note_history").fetchone()[0], 0
            )

    @patch("im_bridge.memory_models.extract_memory", return_value="开发进度")
    def test_switch_during_run_and_redelivery(self, extract):
        def switch(*args, **kw):
            self.choose(self.b)
            return AgentResult(True, text="汇总")

        self.http.side_effect = switch
        with patch("im_bridge.memory_models.enabled_revision", return_value=3):
            self.send("@writer 报告进度", "42")
        self.assertFalse(self.ledger()["runs"])
        self.assertTrue(process_one(self.store))
        self.assertFalse(process_one(self.store))
        self.assertFalse(self.ledger()["notes"])
        self.choose(self.a)
        self.send("@writer 报告进度", "42")
        self.assertEqual(self.http.call_count, 1)
        self.assertEqual(extract.call_count, 1)
        self.assertEqual(self.ledger()["runs"][0]["status"], "extracted")
        self.assertEqual(self.ledger()["notes"][0]["body"], "开发进度")

    def test_queue_failure_limit_and_restart(self):
        with patch("im_bridge.memory_models.enabled_revision", return_value=2):
            self.send("@writer 问候", "1")
        with patch(
            "im_bridge.memory_models.extract_memory", side_effect=RuntimeError("no")
        ) as extract:
            for _ in range(3):
                with self.store.connect() as db:
                    db.execute("UPDATE work_runs SET lease_until=0")
                self.assertTrue(process_one(self.store))
            self.assertEqual(extract.call_count, 3)
            self.assertFalse(process_one(self.store))
        self.assertEqual(self.ledger()["runs"][0]["status"], "error")
        self.assertFalse(self.ledger()["notes"])

    def test_run_predecessor_and_assignment(self):
        self.move("create", title="完成项目分析", agent="writer").raise_for_status()
        draft = self.board()[0]
        self.move("ready", draft).raise_for_status()
        ready = self.board()[0]
        self.move(
            "create", title="检查结果", previous=draft["id"], agent="codex"
        ).raise_for_status()
        self.move("ready", self.board()[0]).raise_for_status()
        check = self.board()[0]
        self.assertEqual(self.move("run", check).status_code, 409)
        self.move("run", ready).raise_for_status()
        self.assertEqual(self.move("run", ready).status_code, 409)
        self.assertEqual(self.http.call_count, 1)
        self.assertEqual(self.board()[0]["state"], "review")
        self.move("accept", self.board()[0]).raise_for_status()
        self.move("run", check).raise_for_status()
        self.assertEqual(self.codex.call_count, 1)
        self.assertIn("首屏图片", self.codex.call_args.args[0])
        self.assertEqual(self.board()[0]["state"], "review")
        self.choose(self.b)
        self.assertFalse(self.board())
        self.assertEqual(self.move("run", check).status_code, 404)

    def test_no_retry_after_unknown_result(self):
        self.move("create", title="整理功能", agent="writer").raise_for_status()
        self.move("ready", self.board()[0]).raise_for_status()
        self.http.return_value = AgentResult(False)
        self.assertEqual(self.move("run", self.board()[0]).status_code, 409)
        unknown = self.board()[0]
        self.assertEqual(unknown["state"], "unknown")
        self.assertEqual(self.move("assign", unknown, agent="codex").status_code, 409)
        self.move("reconcile", unknown).raise_for_status()
        self.move("assign", self.board()[0], agent="codex").raise_for_status()
        self.assertEqual(self.board()[0]["state"], "draft")
        self.assertEqual(self.http.call_count, 1)

    def test_explicit_private_lookup(self):
        from im_bridge.message_router import IncomingMessage

        self.cfg.feishu.owner_open_id = "ou_owner_one"

        def recall(actor, n, direct=True):
            return self.router.process(
                IncomingMessage(
                    "feishu",
                    "/project-memory",
                    "text",
                    "private",
                    actor,
                    is_direct=direct,
                    platform_msg_id=str(n),
                )
            ).text

        self.change("submit", body="一月计划").raise_for_status()
        self.change("approve", self.ledger()["notes"][0]).raise_for_status()
        self.assertNotIn("一月计划", recall("ou_owner_one", 1))
        self.change("grant", self.ledger()["notes"][0]).raise_for_status()
        self.assertIn("一月计划", recall("ou_owner_one", 2))
        self.assertNotIn("一月计划", recall("ou_owner_one", 3, False))
        self.assertNotIn("一月计划", recall("ou_owner_two", 4))
        self.change("revoke", self.ledger()["notes"][0]).raise_for_status()
        self.assertNotIn("一月计划", recall("ou_owner_one", 5))
        self.flash.assert_not_called()

    def test_independent_receiver_grants_are_private_and_account_bound(self):
        from types import SimpleNamespace

        from im_bridge.deepseek_provider import LoopError
        from im_bridge.project_workspace import workspace_choice
        from im_bridge.work_ledger import owner_hash, recall

        receiver = self.dir / "receiver.yaml"
        self.cfg.source_path = self.dir / "desktop.yaml"
        self.cfg.independent_feishu_config = receiver.name
        self.cfg.feishu.owner_open_id = "ou_desktop"

        def account(owner):
            receiver.write_text(f"feishu:\n  owner_open_id: {owner}\n")

        def lookup(actor):
            msg = SimpleNamespace(
                workspace_snapshot=workspace_choice(self.store),
                platform="feishu",
                is_direct=True,
                sender_id=actor,
            )
            return recall(self.store, msg, "/project-memory")

        self.change("submit", body="仅限单条授权").raise_for_status()
        self.change("approve", self.ledger()["notes"][0]).raise_for_status()
        self.assertEqual(self.ledger()["feishu_binding"], "unconfigured")
        self.assertEqual(
            self.change("grant", self.ledger()["notes"][0]).status_code, 409
        )
        account("ou_first")
        first = self.ledger()["notes"][0]
        self.assertEqual(self.ledger()["feishu_binding"], "following")
        self.assertEqual(first["feishu_grant"], "none")
        self.assertEqual(self.change("grant", first, grant_token="").status_code, 409)
        account("ou_next")
        self.assertEqual(self.change("grant", first).status_code, 409)
        self.assertEqual(self.ledger()["notes"][0]["revision"], first["revision"])
        self.change("grant", self.ledger()["notes"][0]).raise_for_status()
        self.assertIn("仅限单条授权", lookup("ou_next"))
        with self.assertRaises(LoopError):
            lookup("ou_desktop")
        account("ou_first")
        with self.assertRaises(LoopError):
            lookup("ou_next")
        old = self.ledger()["notes"][0]
        self.assertEqual(old["feishu_grant"], "other")
        self.assertFalse(old["granted"])
        self.assertNotIn("仅限单条授权", lookup("ou_first"))
        self.assertEqual(self.change("grant", old).status_code, 409)
        self.assertEqual(
            self.change("regrant", old, grant_token=first["grant_token"]).status_code,
            409,
        )
        for owner in ("ou_first", "ou_next", "ou_desktop"):
            self.assertNotIn(owner, str(self.ledger()))
            self.assertNotIn(owner_hash(owner), str(self.ledger()))
        account("ou_third")
        self.assertEqual(self.change("regrant", old).status_code, 409)
        self.change("regrant", self.ledger()["notes"][0]).raise_for_status()
        self.assertIn("仅限单条授权", lookup("ou_third"))
        account("ou_next")
        self.assertNotIn("仅限单条授权", lookup("ou_next"))
        for invalid in ("[]", "123", "malformed", "["):
            account(invalid)
            ledger = self.ledger()
            self.assertEqual(ledger["feishu_binding"], "unconfigured")
            note = ledger["notes"][0]
            self.assertEqual(note["feishu_grant"], "unknown")
            self.assertFalse(note["grant_token"])
        receiver.unlink()
        self.change("revoke", self.ledger()["notes"][0]).raise_for_status()
        account("ou_third")
        self.assertNotIn("仅限单条授权", lookup("ou_third"))

    def test_grant_guard_checks_note_and_binding_even_when_following_again(self):
        self.cfg.feishu.owner_open_id = "ou_sample"
        for content in ["第一条", "第二条"]:
            self.change("submit", body=content).raise_for_status()
            self.change("approve", self.ledger()["notes"][0]).raise_for_status()

        def bind(fixed):
            rows = self.client.get("/workspace-entries").json()
            row = next(r for r in rows if r["entry"] == "feishu_dm")
            self.client.post(
                "/workspace-entries",
                json={
                    "entry": "feishu_dm",
                    "bind": fixed,
                    "revision": self.rev,
                    "version": row["version"],
                },
            ).raise_for_status()

        newest, earlier = self.ledger()["notes"]
        self.assertEqual(
            self.change(
                "grant", newest, grant_token=earlier["grant_token"]
            ).status_code,
            409,
        )
        bind(True)
        self.assertEqual(self.ledger()["feishu_binding"], "pinned")
        bind(False)
        self.assertEqual(self.ledger()["feishu_binding"], "following")
        self.assertEqual(self.change("grant", newest).status_code, 409)
        self.change("grant", self.ledger()["notes"][0]).raise_for_status()
        self.choose(self.b)
        bind(True)
        self.choose(self.a)
        self.assertEqual(self.ledger()["feishu_binding"], "other_project")
        granted, unused = self.ledger()["notes"]
        self.assertFalse(unused["grant_token"])
        self.assertEqual(self.change("grant", unused).status_code, 409)
        self.b.rmdir()
        self.assertEqual(self.ledger()["feishu_binding"], "suspended")
        self.change("revoke", granted).raise_for_status()
        self.assertEqual(self.ledger()["notes"][0]["feishu_grant"], "none")

    def test_parallel_codex_isolation(self):
        import threading

        both = threading.Barrier(2, timeout=5)

        def call(*args, **kwargs):
            both.wait()
            return AgentResult(True, text="检查完成")

        self.codex.side_effect = call
        for index in range(2):
            self.move(
                "create", title=f"核对模块 {index}", agent="codex"
            ).raise_for_status()
            self.move("ready", self.board()[0]).raise_for_status()
        batch = {t["id"]: t["version"] for t in self.board()}
        self.move("parallel", batch=batch).raise_for_status()
        self.assertEqual([t["state"] for t in self.board()], ["review", "review"])
        self.assertEqual(self.move("parallel", batch=batch).status_code, 409)
        self.assertEqual(self.codex.call_count, 2)

    @patch("im_bridge.deepseek_provider.DeepSeekProvider.json_reply")
    def test_split_atomic_and_no_automatic_dispatch(self, model):
        self.move("create", title="检查实现并审查", agent="codex").raise_for_status()
        parent = self.board()[0]
        first = {"title": "列出实现差异", "agent": "codex", "previous": 0}
        second = {"title": "审查差异", "agent": "writer", "previous": 2}
        model.return_value = {"steps": [first, second]}
        self.assertEqual(self.move("split", parent).status_code, 422)
        self.assertEqual(len(self.board()), 1)
        second["previous"] = 1
        self.move("split", parent).raise_for_status()
        review, analysis, parent = self.board()
        self.assertEqual(review["previous"], analysis["id"])
        self.assertEqual(review["state"], "draft")
        self.assertEqual(self.move("split", parent).status_code, 409)
        self.move("ready", parent).raise_for_status()
        self.assertEqual(self.move("run", self.board()[0]).status_code, 409)
        self.http.assert_not_called()
        self.codex.assert_not_called()

    def sequence(self, model):
        self.move("create", title="分析网站性能", agent="codex").raise_for_status()
        model.return_value = self.proposal()
        self.move("plan", self.board()[0]).raise_for_status()
        board = self.client.get("/work-board").json()
        return board["tasks"][0], board["cost"]["version"]

    @patch("im_bridge.deepseek_provider.DeepSeekProvider.json_reply")
    def test_sequence_summary(self, model):
        parent, price = self.sequence(model)
        model.return_value = {"passed": True, "reason": "已提供具体证据"}
        self.move("execute_plan", parent, cost_version=price).raise_for_status()
        root, second, first = self.board()
        self.assertEqual(
            [root["state"], second["state"], first["state"]], ["review", "done", "done"]
        )
        self.assertIn("首屏图片", str(self.codex.call_args))
        self.assertIn("建议分步排查", str(self.codex.call_args))
        self.assertEqual(model.call_count, 3)
        self.assertEqual(
            self.move("execute_plan", parent, cost_version=price).status_code, 409
        )
        self.assertEqual(self.client.get("/work-board").json()["budget"]["used"], 3)

    @patch("im_bridge.deepseek_provider.DeepSeekProvider.json_reply")
    def test_sequence_stop(self, model):
        parent, price = self.sequence(model)
        self.assertEqual(
            self.move("execute_plan", parent, cost_version=price + 1).status_code, 409
        )
        model.return_value = {"passed": False, "reason": "缺少证据"}
        self.assertEqual(
            self.move("execute_plan", parent, cost_version=price).status_code, 409
        )
        self.assertIn("缺少证据", self.board()[0]["feedback"])
        self.codex.assert_not_called()

    @patch("im_bridge.deepseek_provider.DeepSeekProvider.json_reply")
    def test_sequence_pause_during_check(self, model):
        parent, price = self.sequence(model)

        def pause(*a, **kw):
            root = next(t for t in self.board() if not t["parent"])
            self.move("pause", root).raise_for_status()
            return {"passed": True, "reason": "已通过"}

        model.side_effect = pause
        self.assertEqual(
            self.move("execute_plan", parent, cost_version=price).status_code, 409
        )
        self.restart()
        self.assertCountEqual(
            [t["state"] for t in self.board()], ["paused", "review", "draft"]
        )
        self.codex.assert_not_called()

    @patch("im_bridge.deepseek_provider.DeepSeekProvider.json_reply")
    def test_sequence_budget_and_invalid_review(self, model):
        parent, price = self.sequence(model)
        self.move("budget", limit=2).raise_for_status()
        self.assertEqual(
            self.move("execute_plan", parent, cost_version=price).status_code, 409
        )
        self.assertEqual(self.board(), [parent])
        self.move("budget", limit=3, version=1).raise_for_status()
        model.return_value = {"passed": "true", "reason": "不应通过"}
        self.assertEqual(
            self.move("execute_plan", parent, cost_version=price).status_code, 409
        )
        self.assertEqual(self.board()[0]["state"], "review")
        self.codex.assert_not_called()

    @patch("im_bridge.deepseek_provider.DeepSeekProvider.json_reply")
    def test_sequence_switch(self, model):
        parent, price = self.sequence(model)

        def switch(*a, **kw):
            self.choose(self.b)
            return {"passed": True, "reason": "已通过"}

        model.side_effect = switch
        self.assertEqual(
            self.move("execute_plan", parent, cost_version=price).status_code, 409
        )
        self.assertFalse(self.board())
        self.choose(self.a)
        self.assertEqual(self.board()[0]["state"], "review")
        self.codex.assert_not_called()

    @patch("im_bridge.deepseek_provider.DeepSeekProvider.json_reply")
    def test_sequence_parallel(self, model):
        import threading

        both = threading.Barrier(2, timeout=5)

        def call(*args, **kwargs):
            both.wait()
            return AgentResult(True, text="检查完成")

        self.codex.side_effect = call
        self.move("create", title="对比结果", agent="writer").raise_for_status()
        plan = self.proposal()
        plan["steps"][0]["agent"] = "codex"
        plan["steps"][1]["previous"] = 0
        model.return_value = plan
        self.move("plan", self.board()[0]).raise_for_status()
        price = self.client.get("/work-board").json()["cost"]["version"]
        model.return_value = {"passed": True, "reason": "已通过"}
        self.move(
            "execute_plan", self.board()[0], cost_version=price
        ).raise_for_status()
        self.assertEqual(self.codex.call_count, 2)
        self.assertEqual(self.board()[0]["state"], "review")
        self.assertEqual(self.client.get("/work-board").json()["cost"]["total"], 6)

    @patch("im_bridge.deepseek_provider.DeepSeekProvider.json_reply")
    def test_sequence_no_replay_after_unknown(self, model):
        parent, price = self.sequence(model)
        self.http.return_value = AgentResult(False)
        self.assertEqual(
            self.move("execute_plan", parent, cost_version=price).status_code, 409
        )
        self.restart()
        self.assertEqual(self.board()[0]["state"], "unknown")
        self.assertEqual(
            self.move("execute_plan", parent, cost_version=price).status_code, 409
        )
        self.assertEqual(self.http.call_count, 1)
        self.assertEqual(model.call_count, 1)
        self.codex.assert_not_called()

    @patch("im_bridge.deepseek_provider.DeepSeekProvider.json_reply")
    def test_sequence_reserve_before_review(self, model):
        parent, price = self.sequence(model)
        self.client.post(
            "/work-costs",
            json={
                "action": "configure",
                "revision": self.rev,
                "version": price,
                "currency": "CNY",
                "rates": {},
                "cap": 5000,
                "reserve": 5000,
            },
        ).raise_for_status()
        price = self.client.get("/work-board").json()["cost"]["version"]
        response = self.move("execute_plan", parent, cost_version=price)
        self.assertEqual(response.status_code, 409)
        self.assertIn("费用预算不足", response.json()["detail"])
        self.assertEqual(self.board()[0]["state"], "review")
        self.assertEqual(model.call_count, 1)
        self.codex.assert_not_called()

    @patch("im_bridge.deepseek_provider.DeepSeekProvider.json_reply")
    def test_expired_plan_input_blocks_approval(self, model):
        self.change("submit", body="限制最多三台主机").raise_for_status()
        self.change("approve", self.ledger()["notes"][0]).raise_for_status()
        note = self.ledger()["notes"][0]
        self.change("policy", note, topic="扩容", days=7).raise_for_status()
        for i in range(6):
            self.change("submit", body=f"新消息{i}").raise_for_status()
            self.change("approve", self.ledger()["notes"][0]).raise_for_status()
        self.move("create", title="评估扩容", agent="codex").raise_for_status()
        model.return_value = self.proposal()
        self.move("plan_memory", self.board()[0]).raise_for_status()
        self.assertIn("限制最多三台主机", str(model.call_args))
        with self.store.connect() as db:
            db.execute("UPDATE work_validity SET expires=1 WHERE note=?", (note["id"],))
        parent = self.board()[0]
        self.assertEqual(self.move("approve_plan", parent).status_code, 409)
        price = self.client.get("/work-board").json()["cost"]["version"]
        self.assertEqual(
            self.move("execute_plan", parent, cost_version=price).status_code, 409
        )
        self.assertEqual(len(self.board()), 1)
        self.codex.assert_not_called()

    def proposal(self):
        return {
            "steps": [
                {
                    "title": "梳理目标",
                    "agent": "writer",
                    "previous": 0,
                    "reason": "负责方案",
                    "acceptance": "列出瓶颈",
                },
                {
                    "title": "评估实现",
                    "agent": "codex",
                    "previous": 1,
                    "reason": "代码分析",
                    "acceptance": "给出可验证建议",
                },
            ]
        }

    @patch("im_bridge.deepseek_provider.DeepSeekProvider.json_reply")
    def test_plan_approval_restart_dependency_and_summary(self, model):
        self.move("create", title="分析网站性能", agent="codex").raise_for_status()
        model.return_value = self.proposal()
        self.move("plan", self.board()[0]).raise_for_status()
        self.restart()
        (parent,) = self.board()
        self.assertEqual(parent["plan"], model.return_value["steps"])
        self.assertEqual(self.move("ready", parent).status_code, 409)
        self.assertEqual(
            self.move(
                "create", title="追加", agent="writer", parent=parent["id"]
            ).status_code,
            409,
        )
        self.move("approve_plan", parent).raise_for_status()
        self.assertEqual(self.move("approve_plan", parent).status_code, 409)
        root, second, first = self.board()
        self.assertEqual(second["previous"], first["id"])
        self.assertEqual(first["parent"], root["id"])
        self.assertIn("列出瓶颈", first["title"])
        self.http.assert_not_called()
        self.codex.assert_not_called()
        self.move("ready", second).raise_for_status()
        waiting = self.board()[0]
        self.assertEqual(self.move("run", waiting).status_code, 409)
        self.move("ready", first).raise_for_status()
        self.move("run", self.board()[0]).raise_for_status()
        self.move("accept", self.board()[0]).raise_for_status()
        self.move("run", waiting).raise_for_status()
        self.assertIn("首屏图片", str(self.codex.call_args))
        self.move("accept", self.board()[0]).raise_for_status()
        self.move("ready", root).raise_for_status()
        self.move("run", self.board()[0]).raise_for_status()
        self.assertIn("首屏图片", str(self.codex.call_args))
        self.assertIn("建议分步排查", str(self.codex.call_args))
        self.assertEqual(model.call_count, 1)

    @patch("im_bridge.deepseek_provider.DeepSeekProvider.json_reply")
    def test_plan_memory_choice_and_rejection(self, model):
        self.change("submit", body="项目约束A167").raise_for_status()
        self.change("approve", self.ledger()["notes"][0]).raise_for_status()
        self.move("create", title="制定计划", agent="codex").raise_for_status()
        model.return_value = self.proposal()
        self.move("plan", self.board()[0]).raise_for_status()
        self.assertNotIn("项目约束A167", str(model.call_args))
        self.move("discard_plan", self.board()[0]).raise_for_status()
        self.move("plan_memory", self.board()[0]).raise_for_status()
        self.assertIn("项目约束A167", str(model.call_args))
        self.change("submit", body="新增约束B167").raise_for_status()
        self.change("approve", self.ledger()["notes"][0]).raise_for_status()
        (parent,) = self.board()
        self.assertEqual(self.move("approve_plan", parent).status_code, 409)
        self.move("discard_plan", parent).raise_for_status()
        self.assertNotIn("plan", self.board()[0])
        self.assertEqual(len(self.board()), 1)
        self.codex.assert_not_called()
        self.http.assert_not_called()

    @patch("im_bridge.deepseek_provider.DeepSeekProvider.json_reply")
    def test_plan_rejects_invalid_model_output(self, model):
        self.move("create", title="制定计划", agent="codex").raise_for_status()
        parent = self.board()[0]
        for bad in [
            {"agent": "missing"},
            {"previous": 2},
            {"reason": ""},
            {"title": "api_key=should-never-appear"},
            {"run": True},
        ]:
            data = self.proposal()
            data["steps"][1].update(bad)
            model.return_value = data
            self.assertEqual(self.move("plan", parent).status_code, 422)
            self.assertEqual(self.board(), [parent])

    @patch("im_bridge.deepseek_provider.DeepSeekProvider.json_reply")
    def test_plan_no_agent_substitution(self, model):
        self.move(
            "create", title="@codex 检查首屏加载", agent="writer"
        ).raise_for_status()
        model.return_value = self.proposal()
        self.assertEqual(self.move("plan", self.board()[0]).status_code, 422)
        model.return_value["steps"][0]["agent"] = "codex"
        self.move("plan", self.board()[0]).raise_for_status()
        settings = self.client.get("/desktop-agents").json()
        settings.pop("issues")
        settings["agents"][-1]["responsibility"] = "新职责"
        self.client.put("/desktop-agents", json=settings).raise_for_status()
        self.assertEqual(self.move("approve_plan", self.board()[0]).status_code, 409)
        self.assertEqual(len(self.board()), 1)
