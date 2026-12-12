"""Board acceptance, cross-review and recovery boundaries."""

from concurrent.futures import ThreadPoolExecutor
from unittest import TestCase
from unittest.mock import patch

import test_work_ledger as ledger

from im_bridge.agent_base import AgentResult
from im_bridge.work_dispatch import recover


class DispatchTests(TestCase):
    setUp = ledger.WorkTests.setUp
    restart = ledger.WorkTests.restart
    choose = ledger.WorkTests.choose
    board = ledger.WorkTests.board
    move = ledger.WorkTests.move

    def step(self, action, **extra):
        self.move(action, self.board()[0], **extra).raise_for_status()
        return self.board()[0]

    def budget(self):
        return self.client.get("/work-board").raise_for_status().json()["budget"]

    def ready(self, agent="writer", reviewer="codex"):
        self.move(
            "create", title="给出优化方案", agent=agent, reviewer=reviewer
        ).raise_for_status()
        return self.step("ready")

    def test_inspection_is_a_separate_confirmed_turn(self):
        self.ready()
        first = self.step("run")
        self.assertEqual(first["state"], "review")
        self.codex.assert_not_called()
        self.assertEqual(self.move("accept", first, reviewer="").status_code, 409)
        self.assertEqual(self.move("reviewer", first, reviewer="").status_code, 409)
        inspected = self.step("inspect")
        self.assertIn("首屏图片", self.codex.call_args.args[0])
        self.assertEqual(inspected["state"], "inspected")
        self.assertEqual(inspected["result"], first["result"])
        self.assertIn("建议分步", inspected["feedback"])
        self.assertEqual(self.move("inspect", first).status_code, 409)
        self.assertEqual(
            self.move("assign", inspected, agent="writer").status_code, 409
        )
        self.assertEqual(self.step("return")["state"], "draft")
        self.assertEqual(self.budget()["used"], 2)
        self.assertEqual(self.http.call_count, 1)
        self.step("ready")
        second = self.step("run")
        self.assertIn(inspected["feedback"], self.http.call_args.args[0])
        self.assertEqual(self.move("accept", second).status_code, 409)
        self.step("inspect")
        self.assertEqual(self.step("accept")["state"], "done")
        self.assertEqual(self.budget()["used"], 4)

    def test_reviewer_constraints_and_manual_acceptance(self):
        for agent, reviewer in (
            ("codex", "writer"),
            ("writer", "removed"),
        ):
            self.assertEqual(
                self.move(
                    "create", agent=agent, title="分析", reviewer=reviewer
                ).status_code,
                422,
            )
        ready = self.ready()
        self.assertEqual(self.move("reviewer", ready, reviewer="").status_code, 409)
        paused = self.step("pause")
        self.assertEqual(self.move("assign", paused, agent="removed").status_code, 422)
        self.assertEqual(self.move("reviewer", paused).status_code, 422)
        self.step("reviewer", reviewer="")
        self.step("ready")
        result = self.step("run")
        self.assertEqual(
            self.move("inspect", result, reviewer="codex").status_code, 409
        )
        self.assertEqual(self.step("accept")["state"], "done")
        self.codex.assert_not_called()

    def test_uncertain_review_never_resubmits_and_requires_clean_evidence(self):
        self.ready()
        self.step("run")
        self.codex.return_value = AgentResult(False)
        self.assertEqual(self.move("inspect", self.board()[0]).status_code, 409)
        self.restart()
        uncertain = self.board()[0]
        self.assertEqual(uncertain["state"], "inspect_unknown")
        for action in ("inspect", "accept", "run", "assign", "return"):
            self.assertEqual(
                self.move(action, uncertain, agent="writer").status_code, 409
            )
        for evidence in ["", "api_key=synthetic-private"]:
            self.assertEqual(
                self.move("verify", uncertain, title=evidence).status_code, 422
            )
        inspected = self.step("verify", title="已核实审查意见")
        self.assertEqual(inspected["feedback"], "已核实审查意见")
        self.assertEqual(self.step("accept")["state"], "done")
        self.assertEqual(self.http.call_count, 1)
        self.assertEqual(self.codex.call_count, 1)

    def test_reconcile_review_and_project_budget(self):
        self.assertEqual(self.budget(), {"limit": 0, "used": 0, "version": 0})
        self.move("budget", limit=1).raise_for_status()
        self.assertEqual(self.move("budget", limit=0).status_code, 409)
        self.ready()
        item = self.step("run")
        self.assertEqual(self.move("inspect", item).status_code, 409)
        self.codex.assert_not_called()
        self.choose(self.b)
        self.assertEqual(self.budget(), {"limit": 0, "used": 0, "version": 0})
        self.assertEqual(
            self.move("budget", revision=self.rev - 1, limit=99).status_code, 409
        )
        self.choose(self.a)
        self.assertEqual(self.budget(), {"limit": 1, "used": 1, "version": 1})
        self.move("budget", limit=0, version=1).raise_for_status()
        self.codex.return_value = AgentResult(False)
        self.assertEqual(self.move("inspect", item).status_code, 409)
        self.assertEqual(self.step("reconcile")["state"], "review")
        self.codex.return_value = AgentResult(True, text="建议核对可访问性")
        self.step("inspect")
        self.restart()
        self.assertEqual(self.budget(), {"limit": 0, "used": 3, "version": 2})
        self.assertEqual(self.step("accept")["state"], "done")

    def test_parallel_budget_checked_before_either_job(self):
        self.move("budget", limit=1).raise_for_status()
        self.ready("codex", "")
        self.ready("codex", "")
        batch = {item["id"]: item["version"] for item in self.board()}
        self.assertIn("超过上限", self.move("parallel", batch=batch).text)
        self.assertEqual(self.budget()["used"], 0)
        self.move("budget", limit=2, version=1).raise_for_status()
        self.move("parallel", batch=batch).raise_for_status()
        self.assertEqual(self.budget()["used"], 2)
        self.assertEqual([item["state"] for item in self.board()], ["review", "review"])
        self.assertEqual(self.codex.call_count, 2)

    def test_same_project_concurrent_submission_debited_once(self):
        self.move("budget", limit=1).raise_for_status()
        a, b = self.ready(), self.ready()
        with ThreadPoolExecutor(max_workers=2) as pool:
            replies = list(pool.map(lambda t: self.move("run", t).status_code, [a, b]))
        self.assertEqual(sorted(replies), [200, 409])
        self.assertEqual(self.http.call_count, 1)
        self.assertEqual(self.budget()["used"], 1)

    def test_stale_or_wrong_receipts_are_never_accepted(self):
        self.ready()
        result = self.step("run")
        with self.store.connect() as db:
            original = db.execute("SELECT * FROM work_tasks").fetchone()
        for key, cid in [
            ("", original["cid"]),
            ("other", original["cid"]),
            (original["message_key"], "other"),
        ]:
            with self.store.connect() as db:
                db.execute(
                    "UPDATE work_tasks SET state='running',message_key=?,cid=?,pid=99999999,result='' WHERE id=?",
                    (key, cid, result["id"]),
                )
            with patch("im_bridge.work_dispatch.process_started", side_effect=OSError):
                recover(self.store)
                self.assertEqual(self.board()[0]["state"], "running")
            recover(self.store)
            current = self.board()[0]
            self.assertEqual(current["state"], "unknown")
            self.assertFalse(current["recovered"])
            self.assertFalse(current["result"])
        self.assertEqual(self.http.call_count, 1)

    def test_verifying_an_uncertain_run_provides_the_review_material(self):
        ready = self.ready()
        self.http.return_value = AgentResult(False)
        self.assertEqual(self.move("run", ready).status_code, 409)
        unknown = self.board()[0]
        self.assertEqual(self.move("verify", unknown).status_code, 422)
        self.assertEqual(
            self.move("verify", unknown, title="api_key=synthetic").status_code, 422
        )
        self.step("verify", title="已单独核实图片尺寸")
        self.step("inspect")
        self.assertIn("已单独核实图片尺寸", self.codex.call_args.args[0])
        self.assertEqual(self.http.call_count, 1)

    def test_non_cli_codex_cannot_review(self):
        self.cfg.codex.mode = "api"
        snapshot = self.client.get("/work-board").json()
        self.assertFalse(any(a["can_review"] for a in snapshot["agents"]))
        self.assertEqual(
            self.move(
                "create", agent="writer", title="测试", reviewer="codex"
            ).status_code,
            422,
        )
