from unittest import TestCase

import test_loop_intake as intake

from im_bridge import work_costs
from im_bridge.work_ledger import current


class WorkTrace(TestCase):
    restart = intake.IntakeTests.restart

    def setUp(self):
        intake.IntakeTests.setUp(self)
        self.select("one")
        with self.routes.store.connect() as db:
            self.scope = current(db)
            for key, parent in [("root", ""), ("child", "root"), ("other", "")]:
                db.execute(
                    """INSERT INTO work_tasks(id,workspace,project,title,agent,state,parent,previous,updated)
                VALUES(?,?,?,'PRIVATE_TITLE','codex','draft',?,'',1)""",
                    (key, *self.scope, parent),
                )
                db.execute(
                    "INSERT INTO work_transitions VALUES(?,1,'create','draft','codex','PRIVATE_CID',1)",
                    (key,),
                )

    def select(self, name):
        path = self.dir.resolve() / name
        path.mkdir()
        old = self.client.get("/project-workspace").json()
        self.rev = (
            self.client.put("/project-workspace", json=dict(old, path=str(path)))
            .raise_for_status()
            .json()["revision"]
        )

    def trace(self, status=200, **params):
        response = self.client.get(
            "/work-board/trace", params={"revision": self.rev, "task": "root", **params}
        )
        assert response.status_code == status, response.text
        assert "PRIVATE" not in response.text
        return response.json()

    def fee(self, db, key, state="estimated", outcome="split"):
        db.execute(
            """INSERT INTO work_cost_entries(workspace,project,task,version,action,agent,source,
            reserve,amount,state,outcome,started,calls) VALUES(?,?,?,1,'split','@split','deepseek',0,10,?,?,2,2)""",
            (*self.scope, key, state, outcome),
        )

    def test_scope_totals_and_isolation(self):
        assert self.trace()["attempts"] == 0
        with self.routes.store.connect() as db:
            self.fee(db, "root")
            self.fee(db, "root", "confirmed", "failed")
            self.fee(db, "child", "pending", "check_rejected")
            self.fee(db, "other")
        result = self.trace()
        assert [
            result[k]
            for k in ("tasks", "attempts", "calls", "estimated", "confirmed", "held")
        ] == [2, 3, 6, 10, 10, 10]
        assert len(result["events"]) == 5
        assert "验收条件" in result["events"][0]["hint"]
        assert self.trace(children=False)["attempts"] == 2
        rev = self.rev
        self.select("two")
        self.trace(409, revision=rev)
        self.trace(404)

    def test_stable_pagination_and_stale_guard(self):
        with self.routes.store.connect() as db:
            for _ in range(35):
                self.fee(db, "child")
        first = self.trace()
        assert first["older"] and len(first["events"]) == 30
        args = {"stamp": first["stamp"], "offset": 30}
        last = self.trace(**args)
        assert not last["older"]
        entries = first["events"] + last["events"]
        assert (
            len(entries) == 37
            and len({e["cost"]["id"] for e in entries if "cost" in e}) == 35
        )
        self.trace(409, offset=30)
        with self.routes.store.connect() as db:
            work_costs._bump(db, self.scope)
        self.trace(409, **args)
        args["stamp"] = self.trace()["stamp"]
        with self.routes.store.connect() as db:
            db.execute("UPDATE work_tasks SET version=2 WHERE id='child'")
        self.trace(409, **args)
