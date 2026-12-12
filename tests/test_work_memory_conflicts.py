"""Verify project-local exact deduplication and explicit replacements."""

from concurrent.futures import ThreadPoolExecutor
from types import SimpleNamespace
from unittest import TestCase
from unittest.mock import patch

import test_loop_intake as intake

from im_bridge.project_mcp import ProjectTools
from im_bridge.project_workspace import workspace_choice
from im_bridge.work_ledger import context, process_one, recall


class MemoryConflicts(TestCase):
    restart = intake.IntakeTests.restart
    send = intake.IntakeTests.send

    def setUp(self):
        intake.IntakeTests.setUp(self)
        self.cfg.feishu.owner_open_id = "ou_owner_test"
        self.store = self.routes.store
        self.project = self.dir.resolve() / "样例"
        self.project.mkdir()
        self.select(self.project)
        self.client.post(
            "/project-mcp",
            json={"revision": self.revision, "enabled": True, "version": 0},
        ).raise_for_status()
        self.tools = ProjectTools(self.store.path, str(self.project))

    def select(self, path):
        old = self.client.get("/project-workspace").json()
        result = self.client.put("/project-workspace", json=dict(old, path=str(path)))
        self.revision = result.raise_for_status().json()["revision"]

    def change(self, action, note=None, target=None, **extra):
        data = {"action": action, "revision": self.revision}
        if note:
            data.update(id=note["id"], version=note["revision"])
            if action in {"grant", "regrant"}:
                data["grant_token"] = note["grant_token"]
        if target:
            data.update(target=target["id"], target_version=target["revision"])
        return self.client.post("/work-ledger", json=dict(data, **extra))

    def notes(self, term="", **params):
        return (
            self.client.get("/work-ledger", params=dict(params, q=term))
            .raise_for_status()
            .json()["notes"]
        )

    def add(self, text, approve=False):
        self.change("submit", body=text).raise_for_status()
        if approve:
            self.change("approve", self.notes(text)[0]).raise_for_status()
        return self.notes(text)[0]

    def feishu(self):
        msg = SimpleNamespace(
            workspace_snapshot=workspace_choice(self.store),
            platform="feishu",
            is_direct=True,
            sender_id="ou_owner_test",
        )
        return recall(self.store, msg, "/project-memory")

    def configure(self, note, topic, days=7, action="policy"):
        self.change(action, note, topic=topic, days=days).raise_for_status()
        return self.notes(note["body"])[0]

    def test_expiry_blocks_every_reader_and_revokes_on_renew(self):
        from im_bridge import work_handoff, work_language
        from im_bridge.deepseek_provider import LoopError
        from im_bridge.work_ledger import current, owner_hash

        note = self.configure(self.add("部署窗口周五", True), "发布")
        self.assertGreater(note["expires"], 0)
        self.change("grant", note).raise_for_status()
        before = self.notes()[0]
        self.assertIn("周五", self.feishu())
        self.assertEqual(len(self.tools.memory_search("发布")), 1)
        with self.store.connect() as db:
            scope = current(db)
            owner = owner_hash("ou_owner_test")
            request = work_language.parse("帮我总结项目记忆《部署窗口》")
            self.assertTrue(work_language.resolve(db, scope, owner, request))
            db.execute("UPDATE work_validity SET expires=1 WHERE note=?", (note["id"],))
            self.assertFalse(work_handoff.note(db, scope, note["id"], owner))
            with self.assertRaises(LoopError):
                work_language.resolve(db, scope, owner, request)
        self.assertEqual(context(self.store, workspace_choice(self.store)), "")
        self.assertFalse(self.tools.memory_search())
        self.assertNotIn("周五", self.feishu())
        self.assertFalse(self.notes(approved_only=True))
        expired = self.notes(expired_only=True)[0]
        self.assertFalse(expired["grant_token"])
        self.assertTrue(self.change("submit", body=expired["body"]).json()["expired"])
        self.assertEqual(self.tools.memory_submit(expired["body"])["status"], "待确认")
        self.assertEqual(self.change("grant", before).status_code, 409)
        self.assertEqual(self.change("policy", before, days=0).status_code, 409)
        self.restart()
        self.assertTrue(self.notes()[0]["expired"])
        renewed = self.configure(expired, "发布", 0, "renew")
        self.assertFalse(renewed["expires"] or renewed["granted"])
        self.assertTrue(self.tools.memory_search())
        self.assertNotIn("周五", self.feishu())
        self.change("delete", renewed).raise_for_status()
        with self.store.connect() as db:
            self.assertFalse(db.execute("SELECT * FROM work_validity").fetchall())

    def test_conflict_and_replacement_topic(self):
        old = self.configure(self.add("原有约定", True), "API  版本")
        candidate = self.configure(self.add("新约定"), "ａｐｉ 版本", 30)
        self.assertEqual(candidate["expires"], 0)
        self.assertEqual(self.change("approve", candidate).status_code, 409)
        self.change("replace", candidate, old).raise_for_status()
        new = self.notes()[0]
        self.assertEqual(new["days"], 30)
        self.assertTrue(new["expires"] and new["history"])
        self.assertEqual(self.change("expire", old).status_code, 409)
        self.change("expire", new).raise_for_status()
        self.assertFalse(self.tools.memory_search())
        another = self.configure(self.add("第三条约定", True), "api 版本")
        self.assertEqual(
            self.change(
                "renew", self.notes(expired_only=True)[0], days=7, topic="API 版本"
            ).status_code,
            409,
        )
        self.assertEqual(self.tools.memory_search()[0]["id"], another["id"])
        other = self.project / "子项目"
        other.mkdir()
        self.select(other)
        self.configure(self.add("其他空间", True), "api 版本")

    def test_topic_prioritized_and_legacy_recent(self):
        first = self.configure(self.add("目标样本", True), "订单接口")
        for n in range(6):
            self.add(f"进度 {n}", True)
        choice = workspace_choice(self.store)
        self.assertNotIn("目标样本", context(self.store, choice))
        self.assertTrue(
            context(self.store, choice, "检查订单接口").startswith("目标样本")
        )
        self.assertEqual(
            self.change("policy", first, topic="密码=abc", days=7).status_code, 422
        )
        self.assertEqual(
            self.change("policy", first, topic="ok", days=-1).status_code, 422
        )

    def test_concurrent_approval_and_inherited_policy(self):
        notes = [
            self.configure(self.add(text), "发布窗口", 30) for text in ("周一", "周二")
        ]
        with ThreadPoolExecutor(max_workers=2) as pool:
            results = list(
                pool.map(lambda item: self.change("approve", item).status_code, notes)
            )
        self.assertCountEqual(results, [200, 409])
        old = self.notes(approved_only=True)[0]
        replacement = self.add("周三")
        self.change("replace", replacement, old).raise_for_status()
        saved = self.notes("周三")[0]
        self.assertEqual((saved["topic"], saved["days"]), ("发布窗口", 30))
        self.assertEqual(self.change("approve", self.notes()[0]).status_code, 409)

    def test_duplicate_desktop_mcp_and_authorized_recall(self):
        with ThreadPoolExecutor(max_workers=4) as pool:
            result = list(pool.map(self.tools.memory_submit, ["并发候选"] * 4))
        self.assertEqual(len({r["id"] for r in result}), 1)
        self.assertTrue(all(r == result[0] for r in result))
        self.assertEqual(set(result[0]), {"id", "status"})
        self.assertEqual(self.tools.memory_search(), [])
        self.assertTrue(self.change("submit", body=" 并发候选\n").json()["duplicate"])
        self.assertEqual(len(self.notes()), 1)
        self.change("approve", self.notes()[0]).raise_for_status()
        self.change("grant", self.notes()[0]).raise_for_status()
        before = self.notes()
        again = self.tools.memory_submit("并发候选")
        self.assertEqual(again["status"], "已确认")
        self.assertTrue(again["duplicate"])
        self.assertEqual(self.notes(), before)
        self.assertIn("并发候选", self.feishu())
        other = self.project / "子项目"
        other.mkdir()
        self.select(other)
        self.assertFalse(self.notes())
        self.assertNotEqual(self.add("并发候选")["id"], again["id"])
        self.assertNotIn("并发候选", self.feishu())

    def test_replace_keeps_history_and_revokes_old_grant(self):
        first = self.add("最初的结论")
        self.change("edit", first, body="原先的结论").raise_for_status()
        self.change("approve", self.notes()[0]).raise_for_status()
        self.change("grant", self.notes()[0]).raise_for_status()
        old = self.notes()[0]
        self.assertIn("原先", self.feishu())
        candidate = self.add("未修订的候选")
        self.change("edit", candidate, body="最终的新结论").raise_for_status()
        candidate = self.notes("最终")[0]
        self.assertEqual(self.notes(approved_only=True), [old])
        self.change("replace", candidate, old).raise_for_status()
        self.assertEqual(len(self.notes()), 1)
        saved = self.notes()[0]
        self.assertEqual(saved["id"], candidate["id"])
        self.assertTrue(saved["approved"])
        self.assertFalse(saved["granted"])
        self.assertEqual(
            [h["body"] for h in saved["history"]],
            ["原先的结论", "最初的结论", "未修订的候选"],
        )
        self.assertEqual(self.change("replace", candidate, old).status_code, 409)
        self.assertEqual(self.tools.memory_search("原先"), [])
        self.assertEqual(self.notes("原先"), [])
        self.assertEqual(
            context(self.store, workspace_choice(self.store)), "最终的新结论"
        )
        self.assertNotIn("结论", self.feishu())
        self.change("grant", saved).raise_for_status()
        self.assertIn("最终", self.feishu())
        self.change("delete", self.notes()[0]).raise_for_status()
        self.assertEqual(self.tools.memory_search(), [])
        with self.store.connect() as db:
            for table in ["work_feishu_grants", "work_note_history", "work_notes"]:
                self.assertEqual(
                    db.execute(f"SELECT count(*) FROM {table}").fetchone()[0], 0
                )

    def test_cross_scope_conflicting_edit_and_stale_replacement(self):
        old = self.add("一号", approve=True)
        new = self.add("二号")
        self.assertEqual(self.change("edit", old, body="二号").status_code, 409)
        self.assertEqual(self.change("replace", old, new).status_code, 409)
        self.change("grant", old).raise_for_status()
        self.assertEqual(self.change("replace", new, old).status_code, 409)
        old = self.notes("一号")[0]
        self.change("edit", new, body="三号").raise_for_status()
        self.assertEqual(self.change("replace", new, old).status_code, 409)
        self.assertIn("一号", self.feishu())
        self.assertFalse(self.notes("一号")[0]["history"])
        child = self.project / "另一项目"
        child.mkdir()
        self.select(child)
        new = self.add("四号")
        self.assertEqual(self.change("replace", new, old).status_code, 409)
        self.assertEqual(self.notes(), [new])
        self.select(self.project)
        self.assertIn("一号", self.feishu())

    def test_automatic_repeated_extraction_does_not_create_more_notes(self):
        with patch("im_bridge.memory_models.enabled_revision", return_value=3):
            self.send("@writer 检查进度", "01")
            self.send("@writer 核对进度", "02")
        with patch("im_bridge.memory_models.extract_memory", return_value="已核对"):
            self.assertTrue(process_one(self.store))
            self.assertTrue(process_one(self.store))
        self.assertEqual(len(self.notes()), 1)
        runs = self.client.get("/work-ledger").json()["runs"]
        self.assertCountEqual([r["status"] for r in runs], ["extracted", "duplicate"])

    def test_existing_duplicates_need_user_review_before_replacement(self):
        old = self.add("先前的决定", approve=True)
        newer = self.add("新的决定")
        with self.store.connect() as db:
            db.execute(
                """INSERT INTO work_notes
                SELECT 'legacy',workspace,project,'legacy',body,approved,revision,updated
                FROM work_notes WHERE id=?""",
                (old["id"],),
            )
        self.assertEqual(self.change("replace", newer, old).status_code, 409)
        self.assertEqual(len(self.notes()), 3)
        duplicate = next(note for note in self.notes() if note["id"] == "legacy")
        self.change("delete", duplicate).raise_for_status()
        self.change("replace", newer, old).raise_for_status()
        self.assertEqual(self.tools.memory_search("先前"), [])
        self.assertEqual(len(self.notes()), 1)
