"""Exercise human-reviewed file replacement against real disposable Git indexes."""

import json
import os
import stat
import subprocess
import sys
import tempfile
from pathlib import Path
from unittest import TestCase, skipUnless
from unittest.mock import patch

from im_bridge import work_patch as proposal
from im_bridge.work_patch import PatchError


def reply(*edits, summary="测试提案"):
    return json.dumps(
        {"summary": summary, "edits": [{"old": old, "new": new} for old, new in edits]},
        ensure_ascii=False,
    )


class WorkPatchTests(TestCase):
    name = "src/Project 文件.py"
    content = b"hello\r\nhello\r\nworld\r\ntoday"

    def git(self, *args):
        return subprocess.run(
            [
                "/usr/bin/git",
                "-c",
                "user.name=Fixture",
                "-c",
                "user.email=test@example.invalid",
                *args,
            ],
            cwd=self.root,
            capture_output=True,
            timeout=5,
            check=True,
            env={
                "PATH": "/usr/bin:/bin",
                "GIT_CONFIG_NOSYSTEM": "1",
                "GIT_CONFIG_GLOBAL": os.devnull,
            },
        ).stdout

    def setUp(self):
        folder = tempfile.TemporaryDirectory()
        self.addCleanup(folder.cleanup)
        self.root = Path(folder.name).resolve() / "repo"
        self.file = self.root / self.name
        self.file.parent.mkdir(parents=True)
        self.file.write_bytes(self.content)
        self.file.chmod(0o750)
        self.git("init", "--quiet", "--template=")
        self.commit()

    def commit(self):
        self.git("add", "--all")
        self.git("commit", "--quiet", "-m", "fixture")

    def pin(self):
        return proposal.pin(str(self.root), self.name)

    def group(self):
        self.other = self.root / "caller.py"
        self.other.write_text("print('world')\n")
        self.commit()
        self.paths = self.name + "\ncaller.py"
        pin = proposal.pin(str(self.root), self.paths)
        self.body = {
            "summary": "同步替换",
            "edits": [
                [{"old": "world", "new": "earth"}],
                [{"old": "'world'", "new": "'earth'"}],
            ],
        }
        result = proposal.propose(pin, json.dumps(self.body))
        return pin, result.edits, result.digest

    def test_group_scope_and_shape(self):
        pin, edits, digest = self.group()
        self.assertTrue(proposal.belongs(pin, str(self.root), self.paths))
        self.assertFalse(
            proposal.belongs(pin, str(self.root), "caller.py\n" + self.name)
        )
        for paths in (
            "caller.py\ncaller.py",
            self.name + "\n../caller.py",
            "caller.py\n",
            "a\nb\nc\nd\ne",
            self.name + "\n.env",
        ):
            with self.assertRaises(PatchError):
                proposal.pin(str(self.root), paths)
        for changes in (
            [],
            self.body["edits"][:1],
            self.body["edits"] * 2,
            [[{"old": "world", "new": "a", "path": "extra"}], self.body["edits"][1]],
        ):
            with self.assertRaises(PatchError):
                proposal.propose(pin, json.dumps(dict(self.body, edits=changes)))
        with self.assertRaises(PatchError):
            proposal.apply(pin, edits.replace("earth", "other"), digest)
        self.other.write_text("x" * 32768)
        self.commit()
        with self.assertRaises(PatchError):
            proposal.pin(str(self.root), self.paths)

    def test_group_preflight_and_idempotent_recovery(self):
        job = self.group()
        self.other.write_text("external")
        with patch("os.replace") as replaced, self.assertRaises(PatchError):
            proposal.apply(*job)
        replaced.assert_not_called()
        self.assertEqual(self.other.read_text(), "external")
        self.other.write_text("print('world')\n")
        self.file.write_bytes(self.content.replace(b"world", b"earth"))
        before = self.file.stat().st_ino
        proposal.apply(*job)
        proposal.apply(*job)
        self.assertEqual(self.file.stat().st_ino, before)
        self.assertEqual(self.other.read_text(), "print('earth')\n")
        self.assertFalse(self.git("diff", "--cached", "--name-only"))

    def test_group_rollback_preserves_external_saves(self):
        job = self.group()
        replace = os.replace

        def fail(src, dst, **kw):
            if dst == "caller.py":
                if external:
                    self.file.write_text("external")
                raise OSError("fixture")
            return replace(src, dst, **kw)

        for external in (False, True):
            with (
                patch("os.replace", side_effect=fail),
                self.assertRaises(PatchError) as err,
            ):
                proposal.apply(*job)
            self.assertIn(self.name if external else "已撤回", str(err.exception))
            self.assertEqual(
                self.file.read_bytes(), b"external" if external else self.content
            )
            self.assertEqual(self.other.read_text(), "print('world')\n")
            self.assertFalse(list(self.root.rglob(".cybersam-*")))

    def test_preview_and_apply_are_separate(self):
        baseline = self.git("rev-parse", "HEAD")
        (self.root / "other.txt").write_text("unrelated")
        pin = self.pin()
        self.assertTrue(proposal.belongs(pin, str(self.root), self.name))
        self.assertFalse(proposal.belongs(pin, str(self.root.parent), self.name))
        self.assertFalse(proposal.belongs(pin, str(self.root), "other.txt"))
        self.assertNotIn("hello", pin)
        self.assertEqual(proposal.read_source(pin), self.content.decode())
        result = proposal.propose(pin, reply(("today", "明天"), ("world", "today")))
        self.assertTrue(proposal.matches(pin, result.edits, result.diff, result.digest))
        self.assertIn("-world\r\n", result.diff)
        self.assertIn("+明天\n\\ No newline at end of file\n", result.diff)
        self.assertEqual(result.summary, "测试提案")
        self.assertEqual(self.file.read_bytes(), self.content)
        proposal.apply(pin, result.edits, result.digest)
        self.assertEqual(
            self.file.read_bytes(), "hello\r\nhello\r\ntoday\r\n明天".encode()
        )
        self.assertEqual(self.git("rev-parse", "HEAD"), baseline)
        self.assertFalse(self.git("diff", "--cached", "--name-only"))
        self.assertEqual(stat.S_IMODE(self.file.stat().st_mode), 0o750)
        inode = self.file.stat().st_ino
        proposal.apply(pin, result.edits, result.digest)
        self.assertEqual(self.file.stat().st_ino, inode)
        self.assertFalse(list(self.file.parent.glob(".cybersam-*")))

    def test_malformed_and_ambiguous_proposals_are_rejected(self):
        pin = self.pin()
        valid = reply(("world", "ok"))
        for raw in [
            "",
            "[]",
            "null",
            "text",
            "~~~" + valid,
            valid + " more",
            '{"summary": "wrong",' + valid[1:],
            valid[:-1] + ', "path": "other.txt"}',
            valid.replace('"old"', '"bad"'),
            reply(),
            reply(("hello", "no")),
            reply(("world", "world")),
            reply(("absent", "value")),
            reply(("", "x")),
            reply(("world", "1"), ("orl", "2")),
            reply(("world", 42)),
            reply(("world", "\x00")),
            reply(("world", "\u202e")),
            reply(("world", "a" * proposal.MAX_REPLY)),
            reply(("world", "ok"), summary=" "),
            reply(("world", "ok"), summary="secret=placeholder"),
            reply(("world", "password: placeholder")),
            reply(("world", "a" * 200), summary="a" * 801),
        ]:
            with self.subTest(raw=raw[:40]), self.assertRaises(PatchError) as exc:
                proposal.propose(pin, raw)
            self.assertNotIn("placeholder", str(exc.exception))
        self.assertEqual(self.file.read_bytes(), self.content)

    def test_refuse_traversal_private_and_untracked(self):
        for path in [
            "/tmp/other",
            "src/../" + self.name,
            "src//file",
            ".git/config",
            "src/./file",
            "src/link/../file",
            "*.py",
            "src\\file",
            "src/file\n",
            "./" + self.name,
        ]:
            with self.subTest(path=path), self.assertRaises(PatchError):
                proposal.pin(str(self.root), path)
        for name in (
            "config.yaml",
            "AGENTS.md",
            "Secrets.txt",
            ".hidden",
            "ssh.key",
            "notes.py",
        ):
            (self.root / name).write_text(
                "token: placeholder" if name == "notes.py" else "plain"
            )
        self.commit()
        (self.root / "new.py").write_text("untracked")
        for name in (
            "config.yaml",
            "AGENTS.md",
            "Secrets.txt",
            ".hidden",
            "ssh.key",
            "notes.py",
            "new.py",
        ):
            with self.subTest(name=name), self.assertRaises(PatchError):
                proposal.pin(str(self.root), name)
        with self.assertRaises(PatchError):
            proposal.pin(str(self.file.parent), self.file.name)

    def test_conflicting_edits_staged_files_and_moved_head(self):
        pin = self.pin()
        result = proposal.propose(pin, reply(("world", "yes")))
        self.file.write_text("my new text")
        with self.assertRaises(PatchError):
            self.pin()
        with self.assertRaises(PatchError):
            proposal.apply(pin, result.edits, result.digest)
        self.assertEqual(self.file.read_text(), "my new text")
        self.git("add", "--", self.name)
        with self.assertRaises(PatchError):
            self.pin()
        self.file.write_bytes(self.content)
        with self.assertRaises(PatchError):
            proposal.apply(pin, result.edits, result.digest)
        (self.root / "other.txt").write_text("unrelated")
        self.commit()
        with self.assertRaises(PatchError):
            proposal.read_source(pin)
        self.assertEqual(self.file.read_bytes(), self.content)

    def test_links_and_noncanonical_paths(self):
        pin = self.pin()
        result = proposal.propose(pin, reply(("world", "yes")))
        outside = self.root.parent / "outside"
        outside.write_bytes(self.content)
        outside.chmod(0o750)
        os.link(self.file, self.root / "duplicate")
        with self.assertRaises(PatchError):
            self.pin()
        self.file.unlink()
        self.file.symlink_to(outside)
        with self.assertRaises(PatchError):
            proposal.apply(pin, result.edits, result.digest)
        self.file.unlink()
        self.file.parent.rmdir()
        outside.rename(self.root.parent / self.file.name)
        self.file.parent.symlink_to(self.root.parent)
        with self.assertRaises(PatchError):
            self.pin()
        with self.assertRaises(PatchError):
            proposal.apply(pin, result.edits, result.digest)
        self.assertEqual(self.file.read_bytes(), self.content)

    def test_payload_and_diff_integrity(self):
        pin = self.pin()
        result = proposal.propose(pin, reply(("world", "yes")))
        self.assertFalse(
            proposal.matches(pin, result.edits, result.diff + "!", result.digest)
        )
        for identity, edits, digest in [
            (pin, result.edits, "0" * 64),
            (pin, result.edits.replace("yes", "no"), result.digest),
            (pin + " ", result.edits, result.digest),
        ]:
            with self.assertRaises(PatchError):
                proposal.apply(identity, edits, digest)
        self.assertEqual(self.file.read_bytes(), self.content)

    def test_external_save_before_replace_cleans_temporary_file(self):
        pin = self.pin()
        result = proposal.propose(pin, reply(("world", "yes")))
        with (
            patch.object(
                proposal.os,
                "fsync",
                side_effect=lambda fd: self.file.write_text("new text"),
            ),
            self.assertRaises(PatchError),
        ):
            proposal.apply(pin, result.edits, result.digest)
        self.assertEqual(self.file.read_text(), "new text")
        self.assertFalse(list(self.file.parent.glob(".cybersam-*")))

    def test_git_operations_ignore_external_filters_and_host_environment(self):
        (self.root / ".gitattributes").write_text("*.py filter=unused\n")
        self.commit()
        self.git("config", "filter.unused.clean", "touch unexpected; cat")
        self.git("config", "core.fsmonitor", "touch unwanted")
        with patch.dict(
            os.environ, GIT_DIR="/nonexistent", GIT_WORK_TREE="/nonexistent"
        ):
            pin = self.pin()
            result = proposal.propose(pin, reply(("world", "yes")))
            proposal.apply(pin, result.edits, result.digest)
        self.assertFalse((self.root / "unexpected").exists())
        self.assertFalse((self.root / "unwanted").exists())

    def test_nontext_large_or_protected_files_fail_closed(self):
        for content in (b"\xff", b"\0", b"a" * (proposal.MAX_FILE + 1), b"    "):
            self.file.write_bytes(content)
            self.commit()
            with self.assertRaises(PatchError):
                self.pin()
        self.file.write_bytes(self.content)
        self.file.chmod(0o400)
        self.commit()
        with self.assertRaises(PatchError):
            self.pin()

    def test_nested_repository_boundary_and_swapped_directory(self):
        pin = self.pin()
        marker = self.file.parent / ".git"
        marker.mkdir()
        with self.assertRaises(PatchError):
            proposal.read_source(pin)
        marker.rmdir()
        self.file.parent.rename(self.root / "old")
        self.file.parent.mkdir()
        self.file.write_bytes(self.content)
        self.file.chmod(0o750)
        with self.assertRaises(PatchError):
            proposal.read_source(pin)

    def test_changed_temporary_not_installed(self):
        pin = self.pin()
        result = proposal.propose(pin, reply(("world", "yes")))

        def tamper(fd):
            (temporary,) = self.file.parent.glob(".cybersam-*")
            temporary.write_text("unreviewed")

        with (
            patch.object(proposal.os, "fsync", side_effect=tamper),
            self.assertRaises(PatchError),
        ):
            proposal.apply(pin, result.edits, result.digest)
        self.assertEqual(self.file.read_bytes(), self.content)
        self.assertFalse(list(self.file.parent.glob(".cybersam-*")))

    def test_malformed_unicode_replies_cannot_reach_sqlite(self):
        pin = self.pin()
        valid = reply(("world", "sample"), summary="fixture")
        for bad in (
            valid.replace("fixture", r"\ud800"),
            valid.replace("sample", r"\udcff"),
            valid.replace("fixture", "\ud800"),
        ):
            with self.assertRaises(PatchError):
                proposal.propose(pin, bad)

    @skipUnless(sys.platform == "darwin", "requires macOS ACL and xattr")
    def test_mac_protected_metadata_is_not_dropped(self):
        for command, undo in (
            (["/bin/chmod", "+a", "everyone deny execute"], ["/bin/chmod", "-N"]),
            (
                ["/usr/bin/xattr", "-w", "com.example.fixture", "tag"],
                ["/usr/bin/xattr", "-d", "com.example.fixture"],
            ),
            (["/usr/bin/chflags", "hidden"], ["/usr/bin/chflags", "nohidden"]),
        ):
            with self.subTest(command=command[0]):
                pin = self.pin()
                result = proposal.propose(pin, reply(("world", "yes")))
                before = self.file.stat()
                subprocess.run([*command, self.file], check=True, timeout=5)
                try:
                    with self.assertRaises(PatchError):
                        self.pin()
                    with self.assertRaises(PatchError):
                        proposal.apply(pin, result.edits, result.digest)
                    self.assertTrue(os.path.samestat(before, self.file.stat()))
                    self.assertEqual(self.file.read_bytes(), self.content)
                finally:
                    subprocess.run([*undo, self.file], check=True, timeout=5)

    def test_different_group_on_temporary_file_preserves_original(self):
        pin = self.pin()
        result = proposal.propose(pin, reply(("world", "yes")))
        original = self.file.stat()
        fstat = os.fstat

        def different_group(fd):
            st = fstat(fd)
            if stat.S_ISREG(st.st_mode) and st.st_size == 0:
                fields = list(st)
                fields[stat.ST_GID] = original.st_gid + 1
                return os.stat_result(fields)
            return st

        with (
            patch.object(proposal.os, "fstat", side_effect=different_group),
            self.assertRaises(PatchError),
        ):
            proposal.apply(pin, result.edits, result.digest)
        self.assertTrue(os.path.samestat(original, self.file.stat()))
        self.assertFalse(list(self.file.parent.glob(".cybersam-*")))
