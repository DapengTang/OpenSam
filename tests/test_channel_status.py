import json
import logging
import os
from pathlib import Path
import tempfile
import time
import unittest
from unittest.mock import Mock, patch
from fastapi import HTTPException
from im_bridge.channel_status import ChannelStatus, read_channels, SafeStreamLog
from im_bridge.desktop_server import BridgeProcess


class ChannelStatusTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.status = ChannelStatus(self.tmp.name)
        self.addCleanup(self.status.close)

    def test_personal_failure_is_independent_of_stream_and_process_scoped(self):
        key = "dingtalk-personal:sample"
        self.status.set(key, "online", "ready")
        self.status.activity(key, result="reply_failed")
        self.status.set("dingtalk", "online", "ok")
        stream, _, personal = read_channels(self.tmp.name, [os.getpid()])
        self.assertEqual(stream["state"], "online")
        self.assertEqual(personal["platform"], key)
        self.assertEqual(personal["result"], "reply_failed")
        self.assertGreater(personal["result_at"], 0)
        self.assertEqual(len(read_channels(self.tmp.name, [])), 2)

    def test_current_identity_and_freshness_required(self):
        self.status.set('dingtalk', 'online', 'connected')
        self.assertEqual(read_channels(self.tmp.name, [os.getpid()])[0]['state'], 'online')
        self.assertEqual(read_channels(self.tmp.name, [999999])[0]['state'], 'unknown')
        self.assertEqual(read_channels(self.tmp.name, [])[0]['state'], 'stopped')
        data = json.loads(self.status.path.read_text())
        data['updated_at'] = time.time() - 30
        self.status.path.write_text(json.dumps(data))
        self.assertEqual(read_channels(self.tmp.name, [os.getpid()])[0]['state'], 'unknown')
        data['updated_at'] = time.time(); data['started'] = 'different process'
        self.status.path.write_text(json.dumps(data))
        self.assertEqual(read_channels(self.tmp.name, [os.getpid()])[0]['state'], 'unknown')

    def test_stop_clears_online_and_file_is_private(self):
        self.status.set('dingtalk', 'online', 'connected')
        self.assertEqual(self.status.path.stat().st_mode & 0o777, 0o600)
        self.status.close()
        self.assertEqual(read_channels(self.tmp.name, [os.getpid()])[0]['state'], 'stopped')

    def test_sdk_error_safe_even_with_malformed_format_args(self):
        report = Mock(); handler = SafeStreamLog(report)
        err = ImportError('connecting through a SOCKS proxy requires python-socks SECRET-TICKET')
        record = logging.LogRecord('sdk', logging.ERROR, '', 1, 'unknown exception', (err,), (ImportError, err, None))
        handler.emit(record)
        self.assertIn('代理依赖', report.call_args.args[1])
        self.assertNotIn('SECRET', str(report.call_args))

    def test_restart_rejects_external_process(self):
        manager = BridgeProcess('unused', self.tmp.name)
        with self.assertRaises(HTTPException) as error: manager.restart()
        self.assertEqual(error.exception.status_code, 409)

    def test_restart_only_owned_child(self):
        manager = BridgeProcess('unused', self.tmp.name)
        manager.process = Mock(); manager.process.poll.return_value = None
        with patch.object(manager, 'stop') as stop, patch.object(manager, 'start', return_value={'running': True}) as start:
            self.assertTrue(manager.restart()['running']); stop.assert_called_once(); start.assert_called_once()

    def test_stream_online_requires_handshake_and_disconnect_clears_it(self):
        import asyncio
        from unittest.mock import AsyncMock
        from im_bridge.config_loader import DingTalkConfig
        from im_bridge.dingtalk_stream_bot import DingTalkStreamBot
        router = Mock()
        bot = DingTalkStreamBot(DingTalkConfig(mode='stream', app_key='bot', app_secret='secret'), router, self.tmp.name)
        self.addCleanup(bot._feedback.shutdown, wait=True)
        with patch('dingtalk_stream.DingTalkStreamClient') as cls, patch('im_bridge.dingtalk_stream_bot.threading.Thread'):
            client = cls.return_value
            client.keepalive = AsyncMock()
            ws = object(); client.websocket = ws
            bot.start()
            self.assertFalse(any(call.args[1] == 'online' for call in router.channel_status.set.call_args_list))
            asyncio.run(client.keepalive(ws))
            states = [call.args[1] for call in router.channel_status.set.call_args_list]
            self.assertEqual(states, ['online', 'connecting'])
