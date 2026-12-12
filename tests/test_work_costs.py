"""Cost admission and reconciliation, with no credentials or external requests."""

from concurrent.futures import ThreadPoolExecutor
from unittest import TestCase
from unittest.mock import patch

import test_work_ledger as ledger
from fastapi import HTTPException

from im_bridge import usage_meter, work_costs
from im_bridge.agent_base import AgentResult
from im_bridge.work_ledger import current

RATE = {"input": 2_000_000, "cached": 500_000, "output": 3_000_000}
COUNTS = {"input_tokens": 80, "cached_input_tokens": 20, "output_tokens": 10}
EXPECTED = 160


def answer(*args, **kwargs):
    usage_meter.record("codex", COUNTS)
    return AgentResult(True, text="完成")


class CostTests(TestCase):
    restart = ledger.WorkTests.restart
    choose = ledger.WorkTests.choose
    board = ledger.WorkTests.board
    move = ledger.WorkTests.move

    def setUp(self):
        ledger.WorkTests.setUp(self)
        self.codex.side_effect = answer

    def costs(self):
        return self.client.get("/work-board").raise_for_status().json()["cost"]

    def edit(self, action, **body):
        data = {
            "action": action,
            "revision": self.rev,
            "version": self.costs()["version"],
            **body,
        }
        return self.client.post("/work-costs", json=data)

    def config(self, **kwargs):
        return self.edit(
            "configure",
            **{
                "currency": "CNY",
                "cap": 500,
                "reserve": 250,
                "rates": {"codex": RATE},
                **kwargs,
            },
        )

    def ready(self):
        self.move(
            "create", title="机密项目名称不进入费用明细", agent="codex"
        ).raise_for_status()
        self.move("ready", self.board()[0]).raise_for_status()
        return self.board()[0]

    def dispatch(self, task, action="run"):
        return self.move(action, task, cost_version=self.costs()["version"])

    def test_disabled_then_enable_no_repricing_or_cross_project_disclosure(self):
        self.move("run", self.ready()).raise_for_status()
        unpriced = self.costs()
        self.assertEqual(
            (unpriced["spent"], unpriced["held"], unpriced["input_tokens"]), (0, 0, 80)
        )
        self.assertEqual(unpriced["entries"][0]["state"], "unpriced")
        self.assertFalse(unpriced["currency_locked"])
        self.config(currency="USD").raise_for_status()
        self.dispatch(self.ready()).raise_for_status()
        before = self.costs()
        row = before["entries"][0]
        self.assertEqual(
            (row["amount"], row["rate"], row["state"]), (EXPECTED, RATE, "estimated")
        )
        self.assertEqual(
            (before["spent"], before["total"], before["held"]), (EXPECTED, 2, 0)
        )
        self.assertNotIn("机密项目名称", str(before))
        self.assertNotIn("完成", str(before))
        self.assertEqual(self.config().status_code, 409)
        self.config(currency="USD", rates={}).raise_for_status()
        self.assertEqual(self.costs()["entries"][0], row)
        prior = self.rev
        self.choose(self.b)
        self.assertEqual(self.edit("confirm", id=row["id"], amount=99).status_code, 409)
        self.assertEqual(
            self.client.get("/work-costs", params={"revision": prior}).status_code, 409
        )
        self.assertEqual(self.costs()["total"], 0)
        self.choose(self.a)
        self.assertEqual(self.costs()["spent"], EXPECTED)

    def test_no_forged_price_stale_version_or_stale_confirmation(self):
        for invalid in (
            {"reserve": 0},
            {"reserve": 501},
            {"cap": 0},
            {"cap": -1},
            {"currency": "EUR"},
            {"rates": {"unknown": RATE}},
            {"rates": {"codex": {**RATE, "input": 1.3}}},
            {"rates": {"codex": {**RATE, "cached": True}}},
            {"cap": 10**12 + 1},
            {"spent": 0},
            {"rates": {"codex": {**RATE, "extra": 1}}},
        ):
            with self.subTest(case=invalid):
                self.assertEqual(self.config(**invalid).status_code, 422)
        self.assertEqual(self.costs()["version"], 0)
        self.config().raise_for_status()
        old = self.costs()["version"]
        self.config(cap=1000).raise_for_status()
        job = self.ready()
        for extra in ({"cost_version": old}, {}):
            self.assertEqual(self.move("run", job, **extra).status_code, 409)
        self.assertEqual(self.costs()["total"], 0)
        self.codex.assert_not_called()
        self.dispatch(job).raise_for_status()
        before = self.costs()
        row = before["entries"][0]

        def confirm(amount):
            return self.edit(
                "confirm", id=row["id"], amount=amount, version=before["version"]
            ).status_code

        with ThreadPoolExecutor(max_workers=2) as pool:
            self.assertEqual(sorted(pool.map(confirm, [77, 87])), [200, 409])
        self.assertIn(self.costs()["spent"], [77, 87])
        self.assertEqual(self.edit("confirm", id=row["id"], amount=0).status_code, 409)
        self.assertEqual(self.costs()["entries"][0]["state"], "confirmed")

    def test_usage_overshoot_stops_even_retry_and_review_but_not_confirmation(self):
        self.config(cap=100, reserve=100).raise_for_status()
        self.move(
            "create", title="检查", agent="writer", reviewer="codex"
        ).raise_for_status()
        self.move("ready", self.board()[0]).raise_for_status()
        self.dispatch(self.board()[0]).raise_for_status()
        first = self.costs()["entries"][0]
        self.assertEqual((first["state"], first["amount"]), ("pending", 100))
        self.assertEqual(self.dispatch(self.board()[0], "inspect").status_code, 409)
        self.edit("confirm", id=first["id"], amount=0).raise_for_status()
        self.dispatch(self.board()[0], "inspect").raise_for_status()
        self.assertEqual(self.costs()["spent"], EXPECTED)
        self.move("return", self.board()[0]).raise_for_status()
        self.move("ready", self.board()[0]).raise_for_status()
        self.assertEqual(self.dispatch(self.board()[0]).status_code, 409)
        self.assertEqual(self.http.call_count, 1)
        self.assertEqual(self.codex.call_count, 1)
        self.assertEqual(self.costs()["total"], 2)

    def test_rejected_review_does_not_inherit_previous_success(self):
        self.config().raise_for_status()
        self.move(
            "create", title="核对原结果", agent="writer", reviewer="codex"
        ).raise_for_status()
        self.move("ready", self.board()[0]).raise_for_status()
        self.dispatch(self.board()[0]).raise_for_status()
        with patch(
            "im_bridge.desktop_agents.DesktopAgents.send",
            side_effect=HTTPException(409, "执行者配置已变更"),
        ):
            self.assertEqual(self.dispatch(self.board()[0], "inspect").status_code, 409)
        self.assertEqual(self.board()[0]["state"], "review")
        review, original = self.costs()["entries"]
        self.assertEqual(original["outcome"], "review")
        self.assertEqual((review["action"], review["outcome"]), ("inspect", "rejected"))
        self.assertEqual((review["state"], review["amount"]), ("pending", 250))
        self.codex.assert_not_called()

    def test_incomplete_or_mixed_attempts_preserve_reserve(self):
        self.config(cap=5000, reserve=20).raise_for_status()

        def incomplete(*args, **kwargs):
            usage_meter.record("codex", None)
            return answer()

        self.codex.side_effect = incomplete
        self.dispatch(self.ready()).raise_for_status()
        entry = self.costs()["entries"][0]
        self.assertEqual(
            (entry["calls"], entry["missing"], entry["state"], entry["amount"]),
            (2, 1, "pending", EXPECTED),
        )

        def mixed(*args, **kwargs):
            usage_meter.record("deepseek", COUNTS)
            return answer()

        self.codex.side_effect = mixed
        self.dispatch(self.ready()).raise_for_status()
        entry = self.costs()["entries"][0]
        self.assertEqual(
            (entry["state"], entry["amount"], entry["calls"]), ("pending", 20, 2)
        )
        self.assertEqual(self.costs()["held"], EXPECTED + 20)

    def test_round_up_once_per_dispatch_and_explicit_zero_tariff(self):
        self.config(
            rates={"codex": {"input": 1, "cached": 0, "output": 0}}
        ).raise_for_status()

        def twice(*args, **kwargs):
            answer()
            return answer()

        self.codex.side_effect = twice
        self.dispatch(self.ready()).raise_for_status()
        self.assertEqual(self.costs()["spent"], 1)
        self.assertEqual(self.costs()["input_tokens"], 160)
        self.config(
            rates={"codex": {"input": 0, "cached": 0, "output": 0}}
        ).raise_for_status()
        self.dispatch(self.ready()).raise_for_status()
        self.assertEqual(self.costs()["spent"], 1)
        self.assertEqual(self.costs()["entries"][0]["state"], "estimated")

    def test_saved_usage_survives_before_board_update(self):
        self.config().raise_for_status()
        with patch("im_bridge.work_dispatch.complete", return_value=False):
            self.assertEqual(self.dispatch(self.ready()).status_code, 409)
        self.assertEqual(self.costs()["held"], 250)
        with self.store.connect() as db:
            db.execute("UPDATE work_tasks SET pid=99999999")
        for _ in range(2):
            self.restart()
            cost = self.costs()
            self.assertTrue(self.board()[0]["recovered"])
            self.assertEqual(
                (cost["spent"], cost["total"], cost["held"]), (EXPECTED, 1, 0)
            )
            self.assertEqual(cost["entries"][0]["calls"], 1)
        self.codex.assert_called_once()

    @patch("im_bridge.deepseek_provider.DeepSeekProvider.json_reply")
    def test_split_uses_its_own_rate_even_on_invalid_plan(self, split):
        self.config(cap=300, reserve=150, rates={"@split": RATE}).raise_for_status()
        self.move("create", title="拆解", agent="codex").raise_for_status()
        draft = self.board()[0]

        def invalid(*args, **kwargs):
            usage_meter.record("deepseek", COUNTS)
            return {"steps": []}

        split.side_effect = invalid
        self.assertEqual(self.dispatch(draft, "split").status_code, 422)
        self.assertEqual(self.costs()["spent"], EXPECTED)
        self.assertEqual(self.costs()["entries"][0]["outcome"], "failed")
        self.assertEqual(self.dispatch(draft, "split").status_code, 409)
        self.assertEqual(self.costs()["total"], 1)
        split.assert_called_once()
        self.config(cap=800, rates={"@split": RATE}).raise_for_status()

        def valid(*args, **kwargs):
            usage_meter.record("deepseek", COUNTS)
            return {"steps": [{"title": "检查差异", "agent": "codex", "previous": 0}]}

        split.side_effect = valid
        self.dispatch(draft, "split").raise_for_status()
        self.assertEqual(self.costs()["spent"], EXPECTED * 2)
        self.assertEqual(self.costs()["entries"][0]["outcome"], "split")
        self.assertEqual(len(self.board()), 2)
        self.assertEqual(self.client.get("/work-board").json()["budget"]["used"], 0)

    def test_split_recovery_and_paged_history(self):
        self.config(cap=20000).raise_for_status()
        with (
            self.store.connect() as db,
            patch("im_bridge.work_costs.process_started", return_value="test"),
        ):
            db.execute("BEGIN IMMEDIATE")
            scope = current(db)
            for i in range(52):
                work_costs.reserve(
                    db, scope, 1 + i * 2, [(str(i), 1, "split", "@split", "deepseek")]
                )
                if i < 51:
                    work_costs.finish(db, str(i), 1, "split", "failed")
            db.execute(
                "UPDATE work_cost_entries SET pid=99999999 WHERE state='running'"
            )
        self.restart()
        page = self.costs()
        self.assertEqual((page["total"], page["running"], page["pending"]), (52, 0, 52))
        self.assertEqual(page["entries"][0]["outcome"], "interrupted")
        self.assertTrue(page["older"])
        last = page["entries"][-1]["id"]
        second = (
            self.client.get(
                "/work-costs", params={"revision": self.rev, "before": last}
            )
            .raise_for_status()
            .json()
        )
        self.assertEqual(len(second["entries"]), 2)
        self.assertFalse(second["older"])
        self.assertLess(second["entries"][0]["id"], last)
        self.assertEqual(second["held"], 52 * 250)
