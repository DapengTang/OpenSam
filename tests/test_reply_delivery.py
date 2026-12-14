import tempfile
import unittest
from pathlib import Path
from unittest.mock import Mock

from im_bridge.reply_delivery import deliver_reply, chunks
from im_bridge.message_router import OutgoingMessage


class ReplyDeliveryTests(unittest.TestCase):
    def test_last_line_and_long_attachment_credit_are_from_the_same_receipt(self):
        footer = "[本任务由 Sam 加 Codex：「登录改造」处理完成]"
        sent = []
        deliver_reply(OutgoingMessage(text="完整正文", reply_footer=footer), sent.append, self.fail)
        self.assertEqual(sent, ["完整正文\n\n" + footer])
        body = "登录验收结果\n" * 180
        sent.clear()
        deliver_reply(OutgoingMessage(text=body, reply_footer=footer), sent.append,
                      lambda path: sent.append(Path(path).read_text()), byte_limit=512)
        self.assertEqual(sent[1:], [body + "\n\n" + footer, footer])
        sent.clear()
        deliver_reply(OutgoingMessage(text=body, reply_footer=footer), sent.append, lambda _: False, byte_limit=512)
        self.assertEqual("".join(sent[2:-1]), body)
        self.assertEqual(sent[-1], footer)

    def test_short_stays_inline(self):
        text, file = Mock(), Mock()
        deliver_reply(OutgoingMessage(text='**你好**'), text, file)
        text.assert_called_once_with('**你好**'); file.assert_not_called()

    def test_long_keeps_exact_markdown_and_removes_temp_file(self):
        original = '# 报告\n\n| 项目 | 值 |\n|---|---|\n' + '文字🙂' * 1000 + '\n```python\nprint(1)\n```'
        sent = []
        paths = []
        def file(path):
            self.assertEqual(Path(path).read_text(), original)
            self.assertEqual(Path(path).stat().st_mode & 0o777, 0o600)
            paths.append(path)
        response = OutgoingMessage(text=original)
        deliver_reply(response, sent.append, file)
        self.assertEqual(response.text, original)
        self.assertEqual(len(sent), 1)
        self.assertIn('内容摘录：报告', sent[0])
        self.assertFalse(Path(paths[0]).exists())

    def test_attachment_failure_falls_back_without_loss(self):
        original = ('# 结果\n中文🙂\n' * 700)
        sent = []
        deliver_reply(OutgoingMessage(text=original), sent.append, lambda _: False, byte_limit=512)
        self.assertIn('未能完成', sent[1])
        self.assertEqual(''.join(sent[2:]), original)
        self.assertTrue(all(len(part.encode()) <= 512 for part in sent[2:]))

    def test_failed_fallback_is_not_reported_success(self):
        with self.assertRaises(RuntimeError):
            deliver_reply(OutgoingMessage(text='x' * 4000), lambda _: False, lambda _: False)

    def test_original_attachments_and_empty_text(self):
        file = Mock()
        deliver_reply(OutgoingMessage(file_paths=['existing.pdf']), Mock(), file)
        file.assert_called_once_with('existing.pdf')

    def test_unicode_chunks_lossless(self):
        text = '测试🙂\n' * 500
        parts = list(chunks(text, 512))
        self.assertEqual(''.join(parts), text)
        self.assertTrue(all(len(p.encode()) <= 512 for p in parts))

    def test_all_adapters_use_delivery_and_propagate_file_failure(self):
        from im_bridge.dingtalk_bot import DingTalkBot
        from im_bridge.feishu_bot import FeishuBot
        for cls in (DingTalkBot, FeishuBot):
            bot = object.__new__(cls)
            bot.router = None
            bot._send_file = Mock(side_effect=RuntimeError('synthetic upload failure'))
            text = Mock()
            response = OutgoingMessage(text='long' * 1000)
            if cls is DingTalkBot:
                bot._send_text = text
                bot._send_reply('group', 'user', response, True)
                parts = [c.args[2] for c in text.call_args_list]
            else:
                bot._send_text_reply = text
                bot._send_reply('message', 'chat', response)
                parts = [c.args[2] for c in text.call_args_list]
            self.assertEqual(''.join(parts[2:]), response.text)

    def test_table_preview_is_more_than_opening(self):
        body = "情况如下：\n## 项目清单\n| 名称 | 阶段 |\n|---|---|\n| 例子甲 | 评审 |\n| 例子乙 | 开发 |\n" + "说明" * 1000
        sent = []
        deliver_reply(OutgoingMessage(text=body), sent.append, lambda _: True, byte_limit=512)
        self.assertIn("例子甲", sent[0])
        self.assertIn("例子乙", sent[0])
        self.assertLessEqual(len(sent[0].encode()), 512)
