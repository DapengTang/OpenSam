from unittest import TestCase
from unittest.mock import patch

import test_work_ledger as ledger
from fastapi import HTTPException

from im_bridge.restart_check import RestartGate


class RestartChecks(TestCase):
    setUp = ledger.WorkTests.setUp
    restart = ledger.WorkTests.restart
    choose = ledger.WorkTests.choose
    move = ledger.WorkTests.move
    board = ledger.WorkTests.board

    def status(self):
        response = self.client.get("/restart-check").raise_for_status()
        assert response.headers["cache-control"] == "no-store"
        assert "PRIVATE" not in response.text and str(self.dir) not in response.text
        return response.json()

    def prepare(self):
        return self.client.post("/restart-check/prepare")

    def test_other_project_blocks_and_unknown_is_not_replayed(self):
        self.move("create", title="PRIVATE", agent="writer").raise_for_status()
        key = self.board()[0]["id"]
        first = self.status()
        self.choose(self.b)
        assert self.status()["selection"] != first["selection"]
        with self.store.connect() as db:
            db.execute("UPDATE work_tasks SET state='inspecting' WHERE id=?", (key,))
        assert self.status()["active_board"] == 1
        assert self.prepare().status_code == 409
        with self.store.connect() as db:
            db.execute(
                "UPDATE work_tasks SET state='inspect_unknown' WHERE id=?", (key,)
            )
        pending = self.status()
        assert pending["unknown"] == 1 and not pending["blockers"]
        assert self.prepare().raise_for_status().json() == pending
        assert self.move("create", title="test", agent="writer").status_code == 409
        assert self.status() == pending
        self.restart()
        assert self.status() == pending
        self.move("create", title="test", agent="writer").raise_for_status()

    def test_planning_and_memory_leases(self):
        with self.store.connect() as db:
            db.execute("""INSERT INTO work_cost_entries(workspace,project,task,version,action,agent,source,reserve,amount,started)
                VALUES('w','p','t',1,'split','@split','deepseek',0,0,0)""")
        assert self.status()["planning"] == 1
        assert self.prepare().status_code == 409
        with self.store.connect() as db:
            db.execute("UPDATE work_cost_entries SET state='pending'")
            db.execute("""INSERT INTO work_runs(id,workspace,project,revision,status,lease_until)
            VALUES('sample','w','p',1,'processing',9999999999)""")
        assert self.status()["memory"] == 1
        assert self.prepare().status_code == 409
        with self.store.connect() as db:
            db.execute("UPDATE work_runs SET lease_until=0")
        assert self.status()["pending"] == 1
        assert self.prepare().status_code == 200

    def test_project_offline(self):
        assert self.status()["project"] == "ready"
        with self.store.connect() as db:
            db.execute(
                "INSERT INTO cybersam_entry_bindings VALUES('dingtalk_dm',?,91,0)",
                (str(self.a.resolve()),),
            )
        assert not self.status()["suspended"]
        self.a.rename(self.dir / "moved")
        assert self.status()["project"] == "unavailable"
        assert self.status()["suspended"] == ["dingtalk_dm"]

    def test_gate_releases_after_request_failure_and_timeout(self):
        gate = RestartGate()
        with self.assertRaises(HTTPException), gate.board():
            gate.prepare(lambda: {"blockers": []})
        with patch("im_bridge.restart_check.time.monotonic", return_value=100):
            gate.prepare(lambda: {"blockers": []})
            with self.assertRaises(HTTPException), gate.board():
                self.fail()
        with (
            patch("im_bridge.restart_check.time.monotonic", return_value=116),
            gate.board(),
        ):
            assert gate.active == 1
