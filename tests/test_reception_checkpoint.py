"""Offline checkpoint, process-lock and crash-recovery evidence for P3."""
from copy import deepcopy
from contextlib import closing
import asyncio
import importlib.util
import json
import os
from pathlib import Path
import sqlite3
import subprocess
import sys
import tempfile
import unittest
from unittest.mock import patch
import uuid

if importlib.util.find_spec("langgraph") is None:
    raise unittest.SkipTest("Install optional Deep Agents requirements for checkpoint tests")

from im_bridge.channel_status import process_started
from im_bridge.reception_checkpoint import (
    CheckpointError, CheckpointInvocationError, ConversationBusy, MAX_STATE_BYTES,
    OwnerNotDead, ReceptionCheckpointStore, owner_is_dead, validate_public_result,
)


ROOT = Path(__file__).resolve().parents[1]
CURRENT_STARTED = process_started(os.getpid())


def claim(**changes):
    return dict(dict(conversation_id="chat-a", turn_id="turn-a", input_hash="hash-a",
                     owner_id="owner-a", owner_epoch=1, agent_thread_id="thread-a",
                     base_checkpoint_id="", state_schema_version=1,
                     owner_pid=os.getpid(), owner_started=CURRENT_STARTED), **changes)


def payload(text="已理解你的要求。", **changes):
    return dict(dict(result={"status": "answered", "text": text},
        memory={"facts": [{"text": "界面使用蓝色", "source_message_key": "message-a"}]},
        messages=[{"role": "user", "content": [{"type": "text", "text": "请看图片"},
                  {"type": "image_ref", "attachment_id": "attachment-a"}]},
                  {"role": "assistant", "content": text}]), **changes)


class ReceptionCheckpointTests(unittest.TestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory()
        self.addCleanup(self.temp.cleanup)
        self.path = Path(self.temp.name) / "reception-checkpoints.sqlite3"
        self.store = ReceptionCheckpointStore(self.path)

    def run_turn(self, current=None, result=None):
        current = current or claim()
        with self.store.lock(current.get("cid", current.get("conversation_id"))) as lock:
            return self.store.run(current, lambda previous: result or payload(), lock=lock)

    def verify(self, current, checkpoint_id):
        with self.store.lock(current.get("cid", current.get("conversation_id"))) as lock:
            return self.store.verify(current, checkpoint_id, lock=lock)

    def modify_checkpoint(self, checkpoint_id, mutate):
        with self.store._connect() as saver:
            record = saver.get_tuple(self.store._config("thread-a", checkpoint_id))
            checkpoint = deepcopy(record.checkpoint)
            mutate(checkpoint)
            kind, encoded = saver.serde.dumps_typed(checkpoint)
            saver.conn.execute("UPDATE checkpoints SET type=?,checkpoint=? WHERE checkpoint_id=?",
                               (kind, encoded, checkpoint_id))
            saver.conn.commit()

    def test_existing_database_never_opens_a_raw_descriptor(self):
        opened, original = [], os.open
        def observed(path, flags, mode=0o777, **kwargs):
            if Path(path) == self.path:
                self.assertTrue(flags & os.O_EXCL)
                descriptor = original(path, flags, mode, **kwargs)
                opened.append(descriptor)
                return descriptor
            return original(path, flags, mode, **kwargs)
        with patch('im_bridge.reception_checkpoint.os.open', side_effect=observed):
            with self.store._connect() as first:
                with self.store._connect() as second:
                    self.assertEqual(second.conn.execute('SELECT 1').fetchone()[0], 1)
                self.assertEqual(first.conn.execute('SELECT 1').fetchone()[0], 1)
            with self.store._connect(): pass
        self.assertEqual(len(opened), 1)
        self.assertEqual(self.path.stat().st_mode & 0o777, 0o600)

    def test_existing_database_symlink_is_rejected_without_opening_target(self):
        target = self.path.with_name('synthetic-target')
        target.write_bytes(b'synthetic untouched target')
        self.path.symlink_to(target)
        with patch('im_bridge.reception_checkpoint.sqlite3.connect') as connect:
            with self.assertRaisesRegex(CheckpointError, 'symbolic link'):
                with self.store._connect(): pass
            connect.assert_not_called()
        self.assertEqual(target.read_bytes(), b'synthetic untouched target')

    def test_first_turn_and_explicit_base_carry_safe_memory_and_messages(self):
        first = self.run_turn()
        current = claim(turn_id="turn-b", input_hash="hash-b", base_checkpoint_id=first.checkpoint_id)
        observed = []
        with self.store.lock("chat-a") as lock:
            second = self.store.run(current,
                lambda previous: observed.append(previous) or payload("第二轮"), lock=lock)
            verified = self.store.verify(current, second.checkpoint_id, lock=lock)
        self.assertEqual(observed[0]["memory"], first.memory)
        self.assertEqual(observed[0]["messages"][0]["content"][1]["attachment_id"], "attachment-a")
        self.assertEqual(verified.result["text"], "第二轮")
        self.assertEqual(verified.provenance["base_committed_checkpoint_id"], first.checkpoint_id)
        self.assertEqual(self.verify(claim(), first.checkpoint_id), first)
        with self.store._connect() as saver:
            self.assertEqual(saver.conn.execute("PRAGMA synchronous").fetchone()[0], 2)

    def test_latest_orphan_is_never_used_as_next_turn_base(self):
        first = self.run_turn()
        orphan_claim = claim(turn_id="orphan", base_checkpoint_id=first.checkpoint_id)
        orphan = self.run_turn(orphan_claim, payload("不能进入上下文的孤立回复"))
        following = claim(turn_id="next", base_checkpoint_id=first.checkpoint_id)
        observed = []
        with self.store.lock("chat-a") as lock:
            final = self.store.run(following, lambda previous: observed.append(previous) or payload("正确回复"), lock=lock)
        self.assertEqual(observed[0]["result"], first.result)
        self.assertNotEqual(observed[0]["result"], orphan.result)
        self.assertEqual(final.provenance["base_committed_checkpoint_id"], first.checkpoint_id)

    def test_first_turn_requires_thread_unused_even_if_prior_attempt_failed(self):
        with self.store.lock("chat-a") as lock:
            with self.assertRaises(CheckpointInvocationError):
                self.store.run(claim(), lambda previous: (_ for _ in ()).throw(ValueError("failed")), lock=lock)
            with self.assertRaisesRegex(CheckpointError, "unused thread"):
                self.store.run(claim(owner_epoch=2), lambda previous: payload(), lock=lock)

    def test_same_claim_with_committed_base_is_not_invoked_twice(self):
        first = self.run_turn()
        current = claim(turn_id="second", base_checkpoint_id=first.checkpoint_id)
        self.run_turn(current)
        with self.store.lock("chat-a") as lock:
            with self.assertRaisesRegex(CheckpointError, "attempt already exists"):
                self.store.run(current, lambda previous: self.fail("must not invoke twice"), lock=lock)

    def test_provenance_is_trusted_and_all_claim_fields_are_checked(self):
        first = self.run_turn()
        for changes in ({"turn_id": "other"}, {"input_hash": "other"}, {"owner_id": "other"},
                        {"owner_epoch": 2}, {"conversation_id": "other"}, {"state_schema_version": 2},
                        {"owner_pid": 999999999}, {"owner_started": "other process"},
                        {"agent_thread_id": "other"}, {"base_checkpoint_id": "other"}):
            with self.subTest(changes=changes), self.assertRaises(CheckpointError):
                self.verify(claim(**changes), first.checkpoint_id)

    def test_metadata_provenance_cannot_replace_application_state(self):
        first = self.run_turn()
        self.modify_checkpoint(first.checkpoint_id,
            lambda cp: cp["channel_values"]["provenance"].update(input_hash="tampered"))
        with self.assertRaisesRegex(CheckpointError, "provenance"):
            self.verify(claim(), first.checkpoint_id)

    def test_missing_parent_and_unexpected_first_parent_fail(self):
        first = self.run_turn()
        with closing(sqlite3.connect(self.path)) as connection, connection:
            connection.execute("UPDATE checkpoints SET parent_checkpoint_id='missing' WHERE checkpoint_id=?",
                               (first.checkpoint_id,))
        with self.assertRaisesRegex(CheckpointError, "parent"):
            self.verify(claim(), first.checkpoint_id)

    def test_parent_chain_cannot_skip_pending_node_or_committed_base(self):
        first = self.run_turn()
        current = claim(turn_id="second", base_checkpoint_id=first.checkpoint_id)
        second = self.run_turn(current)
        with closing(sqlite3.connect(self.path)) as connection, connection:
            parent = connection.execute("SELECT parent_checkpoint_id FROM checkpoints WHERE checkpoint_id=?",
                                        (second.checkpoint_id,)).fetchone()[0]
            initial = connection.execute("SELECT parent_checkpoint_id FROM checkpoints WHERE checkpoint_id=?", (parent,)).fetchone()[0]
            connection.execute("UPDATE checkpoints SET parent_checkpoint_id=NULL WHERE checkpoint_id=?", (initial,))
        with self.assertRaisesRegex(CheckpointError, "committed base"):
            self.verify(current, second.checkpoint_id)

    def test_cross_conversation_committed_pointer_is_rejected(self):
        first = self.run_turn()
        with self.store.lock("other") as lock, self.assertRaisesRegex(CheckpointError, "provenance"):
            self.store.run(claim(conversation_id="other", turn_id="second", base_checkpoint_id=first.checkpoint_id),
                           lambda previous: self.fail("cross-conversation invoke"), lock=lock)

    def test_get_state_next_tasks_and_interrupts_each_block_terminal(self):
        first = self.run_turn()
        with self.store._connect() as saver:
            graph = self.store._graph(saver)
            state = graph.get_state(self.store._config("thread-a", first.checkpoint_id))
        for field in ("next", "tasks", "interrupts"):
            with self.subTest(field=field):
                changed = state._replace(**{field: ("pending",)})
                with patch.object(type(graph), "get_state", return_value=changed):
                    with self.assertRaisesRegex(CheckpointError, "pending work"):
                        self.verify(claim(), first.checkpoint_id)

    def test_live_or_unknown_owner_never_recovers_even_expired_lease(self):
        self.run_turn()
        current = claim(owner_pid=os.getpid(), owner_started=process_started(os.getpid()), lease_until=0)
        with self.store.lock("chat-a") as lock:
            with self.assertRaises(OwnerNotDead):
                self.store.recover(current, lock=lock)
            with patch("im_bridge.reception_checkpoint.process_started", return_value=""):
                with self.assertRaises(OwnerNotDead):
                    self.store.recover(current, lock=lock)

    def test_recovery_ignores_unrelated_latest_checkpoint(self):
        first = self.run_turn()
        self.run_turn(claim(turn_id="orphan", base_checkpoint_id=first.checkpoint_id), payload("孤立回复"))
        with self.store.lock("chat-a") as lock, patch("im_bridge.reception_checkpoint.owner_is_dead", return_value=True):
            recovered = self.store.recover(claim(), lock=lock)
        self.assertEqual(recovered, first)

    def test_incomplete_failed_turn_has_no_recovery_candidate(self):
        with self.store.lock("chat-a") as lock:
            with self.assertRaises(CheckpointInvocationError):
                self.store.run(claim(), lambda previous: (_ for _ in ()).throw(RuntimeError("safe failure")), lock=lock)
            with patch("im_bridge.reception_checkpoint.owner_is_dead", return_value=True):
                self.assertIsNone(self.store.recover(claim(), lock=lock))

    def test_ambiguous_complete_candidates_are_rejected(self):
        first = self.run_turn()
        with self.store._connect() as saver:
            record = saver.get_tuple(self.store._config("thread-a", first.checkpoint_id))
            checkpoint = deepcopy(record.checkpoint)
            checkpoint["id"] = str(uuid.uuid4())
            saver.put(record.parent_config, checkpoint, record.metadata, {})
        with self.store.lock("chat-a") as lock, patch("im_bridge.reception_checkpoint.owner_is_dead", return_value=True):
            with self.assertRaisesRegex(CheckpointError, "multiple terminal"):
                self.store.recover(claim(), lock=lock)

    def test_closed_tools_and_reference_tool_images_are_supported(self):
        messages = [{"role": "assistant", "content": "", "tool_calls": [{"id": "tool-1", "name": "read_attachment", "args": {}}]},
                    {"role": "tool", "tool_call_id": "tool-1", "content": [{"type": "image_ref", "attachment_id": "attachment-a"}]},
                    {"role": "assistant", "content": "已经查看"}]
        result = self.run_turn(result=payload(messages=messages))
        self.assertEqual(result.messages, messages)

    def test_unclosed_duplicate_and_orphan_tool_results_rejected_before_terminal_write(self):
        variants = [
            [{"role": "assistant", "tool_calls": [{"id": "call-1"}]}],
            [{"role": "tool", "tool_call_id": "unknown", "content": "no"}],
            [{"role": "assistant", "tool_calls": [{"id": "call-1"}, {"id": "call-1"}]}],
            [{"role": "assistant", "tool_calls": [{"id": "call-1"}]}, {"role": "assistant", "content": "premature"}],
            [{"role": "assistant", "invalid_tool_calls": [{"id": "broken"}], "content": "bad"}],
            [{"role": "assistant", "tool_calls": [{"id": "call-1", "name": "a", "args": "{broken"}]},
             {"role": "tool", "tool_call_id": "call-1", "content": "done"}],
        ]
        for index, messages in enumerate(variants):
            with self.subTest(index=index), self.assertRaises(CheckpointInvocationError):
                self.run_turn(claim(agent_thread_id="bad-tools-" + str(index)), payload(messages=messages))

    def test_inline_media_secret_non_json_and_oversized_state_never_persist(self):
        variants = [
            payload(messages=[{"role": "user", "content": [{"type": "image_url", "image_url": {"url": "data:image/png;base64,AAAA"}}]}]),
            payload(messages=[{"role": "user", "content": "data:image/png;base64,AAAA"}]),
            payload(memory={"api_key": "synthetic-private-key"}),
            payload(memory={"note": "Bearer synthetic-private-key"}),
            payload(memory={"note": "sk-synthetic-private-key-123456"}),
            payload(memory={"note": "token=synthetic-private-key"}),
            payload(memory={"note": b"not-json"}),
            payload(memory={"note": float("nan")}),
            payload(memory={"note": "大" * (64 * 1024)}),
            payload(messages=[{"role": "user", "content": "大" * MAX_STATE_BYTES}]),
        ]
        for index, value in enumerate(variants):
            with self.subTest(index=index), self.assertRaises(CheckpointInvocationError):
                self.run_turn(claim(agent_thread_id="unsafe-" + str(index)), value)
        with self.store._connect() as saver:
            for record in saver.list(None):
                self.assertNotEqual(record.checkpoint["channel_values"].get("phase"), "complete")
                self.assertNotIn("synthetic-private-key", repr(record))
                self.assertNotIn("data:image", repr(record))

    def test_provider_exception_details_are_not_written_to_pending_errors(self):
        def fail(previous):
            raise RuntimeError("Bearer synthetic-provider-secret")
        with self.store.lock("chat-a") as lock, self.assertRaises(CheckpointInvocationError):
            self.store.run(claim(), fail, lock=lock)
        with self.store._connect() as saver:
            self.assertNotIn("synthetic-provider-secret", repr(list(saver.list(None))))

    def test_operation_requires_active_correct_conversation_lock(self):
        with self.store.lock("chat-a") as lock:
            with self.assertRaises(CheckpointError):
                self.store.run(claim(conversation_id="other"), lambda previous: payload(), lock=lock)
        with self.assertRaises(CheckpointError):
            self.store.run(claim(), lambda previous: payload(), lock=lock)

    def test_process_death_evidence_is_conservative(self):
        self.assertFalse(owner_is_dead(0, "start"))
        self.assertFalse(owner_is_dead(os.getpid(), ""))
        with patch("im_bridge.reception_checkpoint.os.kill", side_effect=ProcessLookupError):
            self.assertTrue(owner_is_dead(999999, "start"))
        with patch("im_bridge.reception_checkpoint.os.kill", side_effect=PermissionError):
            self.assertFalse(owner_is_dead(999999, "start"))
        with patch("im_bridge.reception_checkpoint.os.kill"), patch("im_bridge.reception_checkpoint.process_started", return_value="new-start"):
            self.assertTrue(owner_is_dead(42, "old-start"))
        with patch("im_bridge.reception_checkpoint.os.kill"), patch("im_bridge.reception_checkpoint.process_started", side_effect=RuntimeError):
            self.assertFalse(owner_is_dead(42, "old-start"))

    def test_recovery_cannot_override_old_owner_with_an_unrelated_dead_pid(self):
        self.run_turn()
        current = claim(owner_pid=os.getpid(), owner_started=process_started(os.getpid()))
        with self.store.lock("chat-a") as lock, self.assertRaisesRegex(CheckpointError, "identity differs"):
            self.store.recover(current, lock=lock, owner_pid=999999999)

    def test_foreign_process_claim_cannot_invoke_model(self):
        with self.store.lock("chat-a") as lock, self.assertRaisesRegex(CheckpointError, "claimed process"):
            self.store.run(claim(owner_pid=999999999), lambda previous: self.fail("foreign invocation"), lock=lock)

    def test_subprocess_death_releases_flock_and_other_conversations_continue(self):
        script = """
import sys
from im_bridge.reception_checkpoint import ReceptionCheckpointStore
store=ReceptionCheckpointStore(sys.argv[1])
with store.lock('chat-a'):
    print('locked',flush=True)
    sys.stdin.readline()
"""
        child = subprocess.Popen([sys.executable, "-c", script, str(self.path)], cwd=ROOT,
                                 stdin=subprocess.PIPE, stdout=subprocess.PIPE, stderr=subprocess.PIPE, text=True)
        try:
            self.assertEqual(child.stdout.readline().strip(), "locked")
            with self.assertRaises(ConversationBusy):
                with self.store.lock("chat-a"):
                    self.fail("same conversation lock acquired")
            with self.store.lock("chat-b"):
                pass
            child.kill()
            child.communicate(timeout=10)
            with self.store.lock("chat-a"):
                pass
        finally:
            if child.poll() is None:
                child.kill()
                child.communicate(timeout=10)

    def test_actual_new_process_recovers_terminal_after_producer_exits(self):
        artifact = Path(self.temp.name) / "synthetic-claim.json"
        script = """
import json,os,sys
from pathlib import Path
from im_bridge.channel_status import process_started
from im_bridge.reception_checkpoint import ReceptionCheckpointStore
store=ReceptionCheckpointStore(sys.argv[1])
claim=json.loads(sys.argv[3]);claim.update(owner_pid=os.getpid(),owner_started=process_started(os.getpid()))
with store.lock('chat-a') as lock:
    result=store.run(claim,lambda previous:json.loads(sys.argv[4]),lock=lock)
    Path(sys.argv[2]).write_text(json.dumps({'claim':claim,'checkpoint_id':result.checkpoint_id}))
    os._exit(17)  # crash before business projection, with flock still held
"""
        completed = subprocess.run([sys.executable, "-c", script, str(self.path), str(artifact), json.dumps(claim()), json.dumps(payload())],
                                   cwd=ROOT, capture_output=True, text=True, timeout=20)
        self.assertEqual(completed.returncode, 17, completed.stderr)
        consumer = """
import json,sys
from pathlib import Path
from im_bridge.reception_checkpoint import ReceptionCheckpointStore
record=json.loads(Path(sys.argv[2]).read_text());store=ReceptionCheckpointStore(sys.argv[1])
with store.lock('chat-a') as lock:
    candidate=store.recover(record['claim'],lock=lock)
    assert candidate.checkpoint_id==record['checkpoint_id']
    assert candidate.messages[0]['content'][1]=={'type':'image_ref','attachment_id':'attachment-a'}
    print(json.dumps(candidate.to_dict()))
"""
        restored = subprocess.run([sys.executable, "-c", consumer, str(self.path), str(artifact)], cwd=ROOT,
                                  capture_output=True, text=True, timeout=20)
        self.assertEqual(restored.returncode, 0, restored.stderr)
        value = json.loads(restored.stdout)
        self.assertEqual(value["result"], payload()["result"])
        self.assertNotIn("base64", restored.stdout)

    def test_result_statuses_do_not_claim_real_engineering(self):
        for status in ("answered", "awaiting_user", "engineering_simulated"):
            self.assertEqual(validate_public_result({"status": status, "text": "有效回复"})["status"], status)
        for result in ({"status": "engineering_queued", "text": "已排队"},
                       {"status": "answered", "text": "回复", "success": False},
                       {"status": "answered", "text": "回复", "reception_status": "awaiting_user"},
                       {"status": "answered", "text": "回复", "task_id": "real-job"}):
            with self.assertRaises(CheckpointError):
                validate_public_result(result)

    @unittest.skipUnless(importlib.util.find_spec("im_bridge.deep_agent_client") and importlib.util.find_spec("deepagents") and importlib.util.find_spec("langchain_openai"),
                         "Optional Deep Agents backend and SDK required for nested-graph integration")
    def test_nested_async_deep_agent_does_not_inherit_outer_sync_checkpointer(self):
        """Exercise the real graph inside run -> sync client -> asyncio.run, no cloud."""
        import httpx
        from im_bridge.agent_base import ReceptionContext, ReceptionPart
        from im_bridge.config_loader import DeepAgentsConfig
        from im_bridge.deep_agent_client import DeepAgentsClient
        from im_bridge.reception_memory import TrustedSource
        from tests.test_deep_agent_runtime import AsyncByteStream, fragments, terminal

        settings = DeepAgentsConfig(model="qwen3.8-flash", base_url="https://reception.invalid/v1",
                                   api_key_env="SAM_CHECKPOINT_SYNTHETIC_KEY")
        with patch.dict(os.environ, {"SAM_CHECKPOINT_SYNTHETIC_KEY": "test-only-no-credential"}):
            client = DeepAgentsClient(settings)
        requests = []
        checkpoint_events = []
        async def handler(request):
            self.assertEqual(request.url.host, "reception.invalid")
            requests.append(json.loads(request.content))
            response = {"action": "answered", "reply": "合成回归回复", "questions": [],
                        "memory_update": {"action": "merge", "facts": [{"text": "项目使用蓝色界面",
                            "source_message_key": "nested-" + str(len(requests) - 1),
                            "kind": "user_stated", "category": "constraint"}]}}
            return httpx.Response(200, headers={"content-type": "text/event-stream"},
                                  stream=AsyncByteStream(fragments([json.dumps(response, ensure_ascii=False)],
                                      name="ReceptionResponse") + terminal()))
        def reject_sync(request):
            raise AssertionError("sync/network model call is forbidden")
        sync_client = httpx.Client(transport=httpx.MockTransport(reject_sync))
        async_client = httpx.AsyncClient(transport=httpx.MockTransport(handler))
        try:
            client._model = lambda *unused: DeepAgentsClient._model(client, sync_client, async_client)
            build_outer = self.store._graph
            def capture_outer(saver, invoke=None):
                graph = build_outer(saver, invoke)
                original_stream = graph.stream
                def stream(*args, **kwargs):
                    for event in original_stream(*args, **kwargs):
                        checkpoint_events.append(deepcopy(event))
                        yield event
                graph.stream = stream
                return graph
            self.store._graph = capture_outer
            base = ""
            for index in range(2):
                current = claim(turn_id="nested-" + str(index), base_checkpoint_id=base)
                observed = []
                def invoke(previous):
                    result = client.execute_reception("项目使用蓝色界面", context=ReceptionContext("chat-a", current["turn_id"],
                        parts=(ReceptionPart("text", text="项目使用蓝色界面"), ReceptionPart("image", attachment_id="attachment-a")),
                        attachment_resolver=lambda aid: (b"synthetic-only-image-bytes", "image/png"),
                        memory_state=previous.get("memory", {}),
                        memory_sources=tuple(TrustedSource("chat-a", "nested-" + str(number), "项目使用蓝色界面", ("attachment-a",))
                                             for number in range(index + 1))))
                    observed.append(result)
                    return {"result": {"status": result.reception_status, "text": result.text},
                            "memory": result.memory_state, "messages": result.checkpoint_messages}
                with self.store.lock("chat-a") as lock:
                    try:
                        candidate = self.store.run(current, invoke, lock=lock)
                    except CheckpointInvocationError:
                        self.fail("nested invocation failed: " + repr([result.metrics for result in observed]))
                self.assertTrue(observed[0].success, observed[0].error)
                self.assertEqual(observed[0].metrics["model_calls"], 1)
                base = candidate.checkpoint_id
                self.assertEqual(candidate.result["text"], "合成回归回复")
                self.assertTrue(any(message.get("tool_calls") for message in candidate.messages))
                self.assertEqual(candidate.memory["facts"][-1]["source_message_key"], current["turn_id"])
                self.assertEqual(candidate.memory["facts"][-1]["text"], "项目使用蓝色界面")
            self.assertEqual(len(requests), 2)
            self.assertIn("data:image/png;base64,", json.dumps(requests))
            self.assertEqual(len(checkpoint_events), 6)
            self.assertNotIn("data:image", json.dumps(checkpoint_events))
            self.assertNotIn("test-only-no-credential", json.dumps(checkpoint_events))
            self.assertNotIn("synthetic-only-image-bytes", json.dumps(checkpoint_events))
            with self.store._connect() as saver:
                namespaces = [row[0] for row in saver.conn.execute("SELECT DISTINCT checkpoint_ns FROM checkpoints")]
            self.assertEqual(namespaces, [""])
        finally:
            sync_client.close()
            asyncio.run(async_client.aclose())


if __name__ == "__main__":
    unittest.main()
