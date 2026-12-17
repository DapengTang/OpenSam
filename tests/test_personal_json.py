"""Synthetic model output only. No live account or delivery."""
import time
import unittest
from unittest.mock import Mock

from im_bridge.deepseek_provider import DeepSeekProvider, LoopError
from im_bridge.persona import checked_personal

DRAFT = '{"action":"clarify","text":"能提供页面名称吗？","personal_claim":false}'
PASS = '{"safe":true}'


class PersonalJSONTests(unittest.TestCase):
    def setUp(self):
        self.provider = object.__new__(DeepSeekProvider)
        self.provider.complete = Mock()
        self.messages = [{"role": "system", "content": "返回 JSON"},
                         {"role": "user", "content": "原始问题"}]
        self.deadline = time.monotonic() + 30

    def run_turn(self, *outputs):
        self.provider.complete.side_effect = [
            {"content": x} if isinstance(x, str) else x for x in outputs
        ]
        return checked_personal(self.provider, "test-model", self.messages, self.deadline)

    def test_review_retry_keeps_draft_and_isolation(self):
        for broken in ("", "[]", "bad", '{"safe":"true"}', "{}", {"content": None}):
            with self.subTest(broken=broken):
                self.provider.complete.reset_mock()
                self.assertEqual(self.run_turn(DRAFT, broken, PASS), "能提供页面名称吗？")
                calls = self.provider.complete.call_args_list
                self.assertEqual(len(calls), 3)
                for call in calls[1:]:
                    self.assertNotIn("原始问题", str(call))
                    self.assertEqual(call.args[1][-1]["content"], "能提供页面名称吗？")
                    self.assertEqual(call.args[2], self.deadline)
                self.assertNotEqual(calls[1].args[1][0], calls[2].args[1][0])

    def test_draft_retry_still_requires_review(self):
        self.assertEqual(self.run_turn('{"action":"reply"}', DRAFT, '{"safe":false}'), "")
        self.assertEqual(len(self.messages), 2)
        self.assertEqual(self.messages[0]["content"], "返回 JSON")

    def test_no_retry_on_refusal_or_silence(self):
        for values in [('{"action":"silent"}',), ('{"personal_claim":true}',),
                       (DRAFT, '{"safe":false}')]:
            self.provider.complete.reset_mock()
            self.assertEqual(self.run_turn(*values), "")
            self.assertEqual(self.provider.complete.call_count, len(values))

    def test_persistent_failure_is_closed_and_names_stage(self):
        for phase, values in [("生成", ["bad", "bad"]), ("审核", [DRAFT, "bad", "bad"])]:
            self.provider.complete.reset_mock()
            with self.assertRaisesRegex(LoopError, phase):
                self.run_turn(*values)
            self.assertEqual(self.provider.complete.call_count, len(values))

    def test_transport_errors_not_replayed(self):
        with self.assertRaisesRegex(LoopError, "timeout"):
            self.run_turn(LoopError("timeout"))
        self.assertEqual(self.provider.complete.call_count, 1)
