import plistlib
import tempfile
import unittest
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import patch

import yaml

from im_bridge import native_clients as clients
from im_bridge.deepseek_credentials import LoopError


class DshClientTests(unittest.TestCase):
    def app(self, identifier):
        directory = tempfile.TemporaryDirectory()
        self.addCleanup(directory.cleanup)
        app = Path(directory.name) / "Client.app"
        (app / "Contents").mkdir(parents=True)
        (app / "Contents/Info.plist").write_bytes(plistlib.dumps({"CFBundleIdentifier": identifier}))
        return clients.application(SimpleNamespace(native=clients.DSH, program=str(app)))

    def test_next_uses_standalone_cli_and_account(self):
        app = self.app("ai.deepseek.dsh.desktop.next")
        with patch("shutil.which", side_effect=["/bin/dsh", "/bin/node"]):
            args, env = clients.dsh_command(app, "")
        self.assertEqual(args[:3], ["/bin/dsh", "--profile", "headless"])
        self.assertIn(str(Path.home() / ".local/bin"), env["PATH"].split(":"))
        self.assertEqual(args.count("--patch"), 2)
        model = yaml.safe_load(Path(args[-1]).read_text())[0]
        self.assertEqual(model["id"], "agent-default-model")
        self.assertEqual(model["config"]["provider"], "deepseek-account")
        self.assertTrue(model["config"]["model"])

    def test_legacy_keeps_bundled_cli_and_profile(self):
        app = self.app("com.deepseek.dsh")
        args, _ = clients.dsh_command(app, "custom")
        self.assertEqual(args[0], str(app / "Contents/Resources/runtime/cli/bin/dsh"))
        self.assertEqual(args[2], "custom")
        self.assertEqual(args.count("--patch"), 1)

    def test_missing_cli_and_unrelated_bundle_are_rejected(self):
        with patch("shutil.which", return_value=None), self.assertRaises(LoopError):
            clients.dsh_command(self.app("ai.deepseek.dsh.desktop.next"), "")
        with self.assertRaises(LoopError):
            self.app("other.app")
