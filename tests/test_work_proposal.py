"""Owner approvals, workspace changes, races and crash windows in the task board."""

from concurrent.futures import ThreadPoolExecutor
from types import SimpleNamespace
from unittest import TestCase
from unittest.mock import patch

import test_work_ledger as ledger
import test_work_patch as files

from im_bridge import work_patch, work_proposal
from im_bridge.agent_base import AgentResult
from im_bridge.codex_client import CodexClient


def result(text):
    return AgentResult(True, text=text)


class ProposalTests(TestCase):
    restart = ledger.WorkTests.restart
    choose = ledger.WorkTests.choose
    board = ledger.WorkTests.board
    move = ledger.WorkTests.move
    git = files.WorkPatchTests.git
    commit = files.WorkPatchTests.commit

    def setUp(self):
        ledger.WorkTests.setUp(self)
        self.root = self.a.resolve()
        self.file = self.root / "src/demo.py"
        self.file.parent.mkdir()
        self.file.write_text("def demo():\n    return 1\n")
        self.git("init", "--quiet", "--template=")
        self.commit()
        self.answer = self.enterContext(patch.object(CodexClient, "read_only_answer"))
        self.author = result(files.reply(("return 1", "return 2")))
        self.passed = result('{"passed":true,"feedback":"改动符合需求。"}')

    def draft(self, **extra):
        args = {
            "agent": "codex",
            "reviewer": "codex",
            "title": "调整返回值",
            "edit_path": "src/demo.py",
        }
        return self.move("create", **dict(args, **extra))

    def next_step(self, action, task=None, **extra):
        task = task or self.board()[0]
        self.move(action, task, **extra).raise_for_status()
        return next(t for t in self.board() if t["id"] == task["id"])

    def ready(self, **extra):
        self.draft(**extra).raise_for_status()
        return self.next_step("ready")

    def reviewed(self, number=2):
        self.answer.side_effect = [
            result(files.reply(("return 1", f"return {number}"))),
            self.passed,
        ]
        item = self.next_step("run", self.ready())
        return self.next_step("inspect", item)

    def apply(self, row, **extra):
        return self.move("apply_patch", row, patch_hash=row["patch_hash"], **extra)

    def group_task(self):
        self.caller = self.root / "caller.py"
        self.caller.write_text("assert demo() == 1\n")
        self.commit()
        self.group_reply = result(
            '{"summary":"同步更新","edits":[[{"old":"return 1","new":"return 2"}],[{"old":"== 1","new":"== 2"}]]}'
        )
        return self.ready(edit_path="src/demo.py\ncaller.py")

    def test_group_review_and_conflict(self):
        item = self.group_task()
        self.answer.side_effect = [
            self.group_reply,
            result('{"passed":false,"feedback":"请验证调用"}'),
            self.group_reply,
            self.passed,
        ]
        preview = self.next_step("run", item)
        prompt = self.answer.call_args.args[1]
        self.assertIn("assert demo()", prompt)
        self.assertIn("return 1", prompt)
        denied = self.next_step("inspect", preview)
        self.assertEqual(self.apply(denied).status_code, 409)
        self.next_step("return", denied)
        preview = self.next_step("run", self.next_step("ready"))
        self.assertIn("请验证调用", self.answer.call_args.args[1])
        checked = self.next_step("inspect", preview)
        self.assertIn("+++ b/caller.py", checked["patch_diff"])
        self.assertIn("+++ b/src/demo.py", checked["patch_diff"])
        self.assertNotIn("原文", self.answer.call_args.args[1])
        self.caller.write_text("editor change")
        self.assertEqual(self.apply(checked).status_code, 409)
        self.assertIn("return 1", self.file.read_text())
        self.assertEqual(self.caller.read_text(), "editor change")
        self.caller.write_text("assert demo() == 1\n")
        self.apply(checked).raise_for_status()
        self.assertIn("return 2", self.file.read_text())
        self.assertIn("== 2", self.caller.read_text())
        self.assertEqual(self.board()[0]["state"], "done")
        self.assertEqual(self.answer.call_count, 4)
        self.assertFalse(self.git("diff", "--cached", "--name-only"))

    def test_group_parallel_overlap(self):
        a = self.group_task()
        b = self.ready(edit_path="caller.py", agent="codex", reviewer="codex")
        response = self.move("parallel", batch={t["id"]: t["version"] for t in (a, b)})
        self.assertEqual(response.status_code, 409)
        self.assertIn("相同文件", response.json()["detail"])
        self.assertTrue(all(t["state"] == "ready" for t in self.board()))
        self.answer.assert_not_called()

    def test_group_interruption_between_paths(self):
        item = self.group_task()
        self.answer.side_effect = [self.group_reply, self.passed]
        reviewed = self.next_step("inspect", self.next_step("run", item))
        original = work_patch._write

        class Interrupted(BaseException):
            pass

        def stop_after_one(*args, **kw):
            written = original(*args, **kw)
            if written:
                raise Interrupted

        with (
            patch.object(work_patch, "_write", side_effect=stop_after_one),
            self.assertRaises(Interrupted),
        ):
            work_patch.apply(*self.group_data(reviewed))
        before = self.file.stat().st_ino
        self.restart()
        self.assertEqual(self.board()[0]["state"], "inspected")
        self.assertIn("== 1", self.caller.read_text())
        self.apply(reviewed).raise_for_status()
        self.assertEqual(self.file.stat().st_ino, before)
        self.assertIn("== 2", self.caller.read_text())
        self.assertEqual(self.answer.call_count, 2)

    def group_data(self, row):
        with self.store.connect() as db:
            return tuple(
                db.execute(
                    "SELECT patch_pin,patch_edits,patch_hash FROM work_tasks WHERE id=?",
                    (row["id"],),
                ).fetchone()
            )

    def test_only_owner_and_two_read_only_sessions(self):
        self.assertIn(
            self.client.get(
                "/work-board", headers={"X-Desktop-Token": "other"}
            ).status_code,
            (401, 403),
        )
        for bad in (
            {"agent": "writer"},
            {"reviewer": "writer"},
            {"reviewer": "missing"},
            {"reviewer": ""},
            {"edit_path": "../file"},
        ):
            with self.subTest(bad=bad):
                self.assertEqual(self.draft(**bad).status_code, 422)
        self.draft().raise_for_status()
        item = self.board()[0]
        for action, arg in [
            ("reviewer", {"reviewer": ""}),
            ("assign", {"agent": "writer"}),
            ("ready", {"edit_path": "other"}),
        ]:
            self.assertEqual(self.move(action, item, **arg).status_code, 422)
        self.assertEqual(self.move("split", item).status_code, 409)
        self.assertEqual(self.draft(parent=item["id"]).status_code, 409)
        self.assertEqual(self.move("ready", item, review_passed=True).status_code, 422)
        self.answer.assert_not_called()

    def test_denial_retry_and_receipt_integrity(self):
        self.answer.side_effect = [
            self.author,
            result('{"passed":false,"feedback":"补充验收条件"}'),
            self.author,
            self.passed,
        ]
        preview = self.next_step("run", self.ready())
        item = self.next_step("inspect", preview)
        self.assertFalse(item["review_passed"])
        self.assertEqual(self.apply(item).status_code, 409)
        self.assertEqual(self.move("accept", item).status_code, 409)
        draft = self.next_step("return", item)
        self.assertFalse(draft["patch_hash"] or draft["patch_diff"])
        preview = self.next_step("run", self.next_step("ready", draft))
        self.assertIn("补充验收条件", self.answer.call_args.args[1])
        item = self.next_step("inspect", preview)
        self.assertTrue(item["review_passed"])
        self.assertEqual(self.move("apply_patch", item).status_code, 409)
        with self.store.connect() as db:
            db.execute("UPDATE work_tasks SET patch_diff=patch_diff||'other'")
        self.assertEqual(self.apply(item).status_code, 409)
        self.assertIn("return 1", self.file.read_text())
        self.codex.assert_not_called()
        self.flash.assert_not_called()

    def test_conflicting_confirmations_same_file(self):
        a, b = self.reviewed(2), self.reviewed(3)
        with ThreadPoolExecutor(max_workers=2) as pool:
            responses = list(pool.map(self.apply, [a, b]))
        self.assertEqual(sorted(r.status_code for r in responses), [200, 409])
        winner = 2 if responses[0].status_code == 200 else 3
        self.assertEqual(self.file.read_text(), f"def demo():\n    return {winner}\n")
        self.assertEqual(
            sorted(t["state"] for t in self.board()), ["done", "inspected"]
        )
        self.assertFalse(self.git("diff", "--cached", "--name-only"))

    def test_switched_projects_and_local_edits(self):
        item = self.reviewed()
        rev = self.rev
        self.choose(self.b)
        self.assertEqual(self.apply(item).status_code, 404)
        self.assertFalse(self.board())
        self.choose(self.a)
        self.assertEqual(self.apply(item, revision=rev).status_code, 409)
        self.file.write_text("edited locally\n")
        self.assertEqual(self.apply(item).status_code, 409)
        self.assertEqual(self.file.read_text(), "edited locally\n")
        self.next_step("return", item)
        ready = self.next_step("ready")
        self.assertEqual(self.move("run", ready).status_code, 422)
        self.assertEqual(self.answer.call_count, 2)

    def test_nested_scope_registered_after_review_blocks_apply(self):
        item = self.reviewed()
        self.choose(self.file.parent)
        self.choose(self.a)
        self.assertEqual(self.apply(item).status_code, 409)
        self.assertIn("return 1", self.file.read_text())

    def test_invalid_reply_and_unknown_review_cannot_be_manually_approved(self):
        self.answer.side_effect = [
            result("no"),
            self.author,
            AgentResult(False),
            self.passed,
        ]
        self.assertEqual(self.move("run", self.ready()).status_code, 409)
        bad = self.board()[0]
        self.assertEqual(bad["state"], "failed")
        self.assertFalse(bad["patch_hash"])
        self.assertIn("格式", bad["result"])
        self.next_step("return", bad)
        preview = self.next_step("run", self.next_step("ready"))
        self.assertEqual(self.move("inspect", preview).status_code, 409)
        uncertain = self.board()[0]
        self.assertEqual(uncertain["state"], "inspect_unknown")
        self.assertEqual(self.move("verify", uncertain, title="通过").status_code, 409)
        self.assertEqual(self.apply(uncertain).status_code, 409)
        item = self.next_step("inspect", self.next_step("reconcile"))
        self.assertTrue(item["review_passed"])
        self.assertEqual(self.answer.call_count, 4)
        self.assertIn("return 1", self.file.read_text())

    def test_crash_between_file_replace_and_database_commit(self):
        item = self.reviewed()
        original = work_patch.apply

        def interrupt(*args):
            original(*args)
            raise RuntimeError("crash")

        with (
            patch.object(work_patch, "apply", side_effect=interrupt),
            self.assertRaises(RuntimeError),
        ):
            self.apply(item)
        inode = self.file.stat().st_ino
        self.restart()
        self.assertEqual(self.board()[0]["state"], "inspected")
        self.apply(item).raise_for_status()
        self.assertEqual(self.board()[0]["state"], "done")
        self.assertIn("return 2", self.file.read_text())
        self.assertEqual(self.file.stat().st_ino, inode)
        self.assertEqual(self.answer.call_count, 2)
        self.assertEqual(self.apply(item).status_code, 409)

    def test_corrupt_incomplete_proposal_recovers_as_failed(self):
        self.answer.return_value = result("not json")
        with patch("im_bridge.work_dispatch.complete", return_value=False):
            self.assertEqual(self.move("run", self.ready()).status_code, 409)
        with self.store.connect() as db:
            db.execute("UPDATE work_tasks SET pid=99999999")
        self.restart()
        task = self.board()[0]
        self.assertFalse(task["recovered"])
        self.assertEqual(task["state"], "failed")
        self.assertFalse(task["patch_hash"])
        self.assertEqual(self.answer.call_count, 1)

    def test_saved_receipts_recover_without_resubmission(self):
        self.answer.side_effect = [self.author, self.passed]
        task = self.ready()
        for action, expected in [("run", "review"), ("inspect", "inspected")]:
            with patch("im_bridge.work_dispatch.complete", return_value=False):
                self.assertEqual(self.move(action, task).status_code, 409)
            with self.store.connect() as db:
                db.execute("UPDATE work_tasks SET pid=99999999")
            self.restart()
            task = self.board()[0]
            self.assertTrue(task["recovered"])
            self.assertTrue(task["patch_hash"])
            self.assertEqual(task["state"], expected)
        self.assertIn("return 1", self.file.read_text())
        self.apply(task).raise_for_status()
        self.assertEqual(self.answer.call_count, 2)

    def test_review_requires_explicit_boolean_and_safe_text(self):
        for raw in [
            '{"passed":1,"feedback":"ok"}',
            '{"passed":true,"feedback":" "}',
            '{"passed":false,"passed":true,"feedback":"yes"}',
            '{"passed":true,"feedback":"api_key=synthetic"}',
            '{"passed":true,"feedback":"ok","path":"other"}',
            "approved",
        ]:
            self.assertFalse(work_proposal.parse_review(raw)[0])

    def test_private_source_never_in_process_arguments(self):
        def run(args, **options):
            self.assertNotIn("fixture source", str(args))
            self.assertEqual(options["stdin"].read(), b"fixture source")
            self.assertIn("--ephemeral", args)
            self.assertIn("--ignore-user-config", args)
            self.assertEqual(args[-1], "-")
            return SimpleNamespace(stdout="", protocol_terminal="completed")

        with patch("im_bridge.codex_client.run_codex", side_effect=run):
            # Use the original method instead of the patched board test double.
            self.original_answer(
                self.cfg.codex, "fixture source", "", private_input=True
            )

    original_answer = staticmethod(CodexClient.read_only_answer)
