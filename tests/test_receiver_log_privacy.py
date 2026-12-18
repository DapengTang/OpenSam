"""Synthetic secret injection at the CLI/transport log boundary; no real sends."""
import io
from pathlib import Path
import subprocess
import sys
import time
from im_bridge.attachment_store import AttachmentError
import tempfile
import unittest
from unittest.mock import Mock, patch

from im_bridge.config_loader import DingTalkConfig, FeishuConfig
from im_bridge.dingtalk_bot import DingTalkBot
from im_bridge.feishu_bot import FeishuBot


class ReceiverLogPrivacyTests(unittest.TestCase):
    secret = 'api_key=SYNTHETIC_PRIVATE_MARKER https://invalid.example/?token=SYNTHETIC_PRIVATE_MARKER'

    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.ding = DingTalkBot(DingTalkConfig(), Mock(), self.tmp.name)
        self.feishu = FeishuBot(FeishuConfig(), Mock(), self.tmp.name)

    def check_logs(self, logger, action):
        with self.assertLogs(logger, level='DEBUG') as captured:
            action()
        self.assertNotIn('SYNTHETIC_PRIVATE_MARKER', '\n'.join(captured.output))
        self.assertTrue(captured.output)

    def test_auth_failure_discards_raw_stdout_and_stderr(self):
        for value in [(1, self.secret, ''), (1, '', self.secret)]:
            with patch.object(self.ding, '_dws_run', return_value=value):
                self.check_logs('im_bridge.dingtalk_bot', lambda: self.assertFalse(self.ding._check_dws_available()))
            with patch.object(self.feishu, '_cli_run', return_value=value), patch('im_bridge.feishu_bot.shutil.which', return_value='fixture'):
                self.check_logs('im_bridge.feishu_bot', lambda: self.assertFalse(self.feishu._check_cli_available()))

    def test_send_and_download_errors_keep_static_failure(self):
        with patch.object(self.ding, '_dws_run', return_value=(1, self.secret, self.secret)):
            def send():
                with self.assertRaisesRegex(RuntimeError, '^DWS text send failed$'):
                    self.ding._send_text('chat', 'actor', self.secret, True)
            self.check_logs('im_bridge.dingtalk_bot', send)
        with patch.object(self.feishu, '_cli_run', return_value=(1, self.secret, self.secret)):
            def send():
                with self.assertRaisesRegex(RuntimeError, '^Feishu receipt missing or inconsistent$'):
                    self.feishu._send_text_reply('message', 'chat', self.secret)
                failing_cli = [sys.executable, "-c", "import sys; sys.stderr.write(sys.argv[1]); sys.exit(1)", self.secret]
                with patch.object(self.feishu, "_cli_base_args", return_value=failing_cli), self.assertRaises(AttachmentError) as caught:
                    self.feishu._download_image("message", {"key": "key", "resource_type": "image"}, time.monotonic() + 5)
                self.assertNotIn("SYNTHETIC_PRIVATE_MARKER", str(caught.exception))
            with self.assertNoLogs('im_bridge.feishu_bot', level='DEBUG'):
                send()

    def test_timeout_does_not_log_argv_or_exception(self):
        for bot, method, module in [(self.ding, '_dws_run', 'im_bridge.dingtalk_bot'),
                                    (self.feishu, '_cli_run', 'im_bridge.feishu_bot')]:
            args = ['chat', '--token', self.secret]
            with patch(module+'.subprocess.run', side_effect=subprocess.TimeoutExpired(args, 1, output=self.secret, stderr=self.secret)):
                self.check_logs(module, lambda: self.assertEqual(getattr(bot, method)(args), (1, '', 'timeout')))

    def test_raw_stderr_and_malformed_event_are_not_logged(self):
        for bot, module in [(self.ding, 'im_bridge.dingtalk_bot'), (self.feishu, 'im_bridge.feishu_bot')]:
            bot._process = Mock(stderr=io.StringIO(self.secret+'\n'))
            self.check_logs(module, bot._read_stderr)
        with patch('im_bridge.dingtalk_bot.deep_images_enabled', return_value=False):
            self.check_logs('im_bridge.dingtalk_bot', lambda: self.ding._handle_event({'data':self.secret}))

    def test_http_error_does_not_log_signed_url_in_traceback(self):
        with patch('im_bridge.dingtalk_bot.httpx.get', side_effect=RuntimeError(self.secret)):
            self.check_logs('im_bridge.dingtalk_bot', lambda: self.assertIsNone(self.ding._download_from_url('https://invalid.example/', 'file')))
