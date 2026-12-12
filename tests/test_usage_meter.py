"""Only synthetic CLI frames and in-memory HTTP responses enter these tests."""

import json
import subprocess
import sys
from concurrent.futures import ThreadPoolExecutor
from threading import Barrier
from time import monotonic
from types import SimpleNamespace
from unittest.mock import Mock, patch

import httpx
import pytest

from im_bridge import usage_meter
from im_bridge.agent_base import SessionContext
from im_bridge.codex_client import CodexClient
from im_bridge.codex_stream import run_codex
from im_bridge.config_loader import AgentHTTPConfig, CodexConfig
from im_bridge.deepseek_provider import FLASH, DeepSeekProvider, LoopError
from im_bridge.http_agent_client import HTTPAgentClient


def response(usage, status=200):
    return httpx.Response(
        status,
        request=httpx.Request("POST", "https://example.invalid"),
        json={
            "usage": usage,
            "choices": [
                {"finish_reason": "stop", "message": {"content": "synthetic text"}}
            ],
        },
    )


def counts(meter):
    return (
        meter.calls,
        meter.missing,
        meter.input_tokens,
        meter.cached_tokens,
        meter.output_tokens,
    )


def test_parallel_and_nested_collection_never_mix():
    barrier = Barrier(2)

    def collect(number):
        with usage_meter.collect() as meter:
            assert usage_meter.current() is meter
            barrier.wait(timeout=5)
            usage_meter.record("codex", {"input_tokens": number, "output_tokens": 1})
            with usage_meter.collect() as inner:
                assert usage_meter.current() is inner
                usage_meter.record("http", None)
            usage_meter.record("codex", {"input_tokens": number, "output_tokens": 2})
        assert usage_meter.current() is None
        assert counts(inner) == (1, 1, 0, 0, 0)
        assert inner.sources == {"http"}
        assert meter.sources == {"codex"}
        return counts(meter)

    with ThreadPoolExecutor(2) as pool:
        assert list(pool.map(collect, [10, 20])) == [(2, 0, 20, 0, 3), (2, 0, 40, 0, 3)]


def test_invalid_values_and_conflicting_aliases_remain_missing():
    usage = {"input_tokens": 10, "output_tokens": 4}
    cases = [
        None,
        [],
        "",
        42,
        {},
        {"input_tokens": 2},
        {"completion_tokens": 1},
        {**usage, "input_tokens": -2},
        {**usage, "output_tokens": True},
        {**usage, "output_tokens": "4"},
        {**usage, "cached_input_tokens": 11},
        {**usage, "prompt_tokens": 3},
        {**usage, "completion_tokens": 3},
        {**usage, "total_tokens": 18},
        {**usage, "input_tokens_details": "n/a"},
        {**usage, "prompt_tokens_details": {"cached_tokens": 1.5}},
        {**usage, "cached_input_tokens": 3, "prompt_cache_hit_tokens": 4},
        {**usage, "prompt_cache_hit_tokens": 3, "prompt_cache_miss_tokens": 6},
        {**usage, "output_tokens": 10**100},
    ]
    with usage_meter.collect() as meter:
        for case in cases:
            usage_meter.record("http", case)
        usage_meter.record("untrusted secret source", usage)
        usage_meter.record("http", {**usage, "debug": "private text"})
    assert counts(meter) == (len(cases) + 2, len(cases) + 1, 10, 0, 4)
    assert meter.sources == {"http"}
    assert "secret" not in repr(meter) and "private" not in repr(meter)


def test_no_collection_does_not_read_response_and_exception_resets_context():
    value = Mock()
    with pytest.raises(httpx.ReadTimeout), usage_meter.collect() as meter:
        usage_meter.post("http", Mock(side_effect=httpx.ReadTimeout("fixture")))
    assert usage_meter.post("http", lambda: value) is value
    value.json.assert_not_called()
    assert counts(meter) == (1, 1, 0, 0, 0)


def test_cli_uses_first_terminal_only_and_tracks_missing_retries(tmp_path):
    def run(*events):
        lines = "\n".join(json.dumps(event) for event in events)
        return run_codex(
            [sys.executable, "-I", "-c", f"print({lines!r})"],
            cwd=tmp_path,
            env=None,
            timeout=5,
        )

    usage = {"input_tokens": 24, "cached_input_tokens": 15, "output_tokens": 5}
    terminal = {"type": "turn.completed", "usage": usage}
    with usage_meter.collect() as meter:
        assert run({"type": "turn.failed"}, terminal).protocol_terminal == "failed"
        assert not run({"type": "item.completed", "usage": usage}).protocol_terminal
        assert (
            run({"type": "turn.completed", "usage": "invalid"}).protocol_terminal
            == "completed"
        )
        result = run({"type": "item.started", "usage": usage}, terminal, terminal)
        assert result.protocol_terminal == "completed"
        assert "usage" not in result.stdout
        with pytest.raises(subprocess.TimeoutExpired):
            run_codex(
                [sys.executable, "-I", "-c", "import time; time.sleep(5)"],
                cwd=tmp_path,
                env=None,
                timeout=0.1,
            )
    assert counts(meter) == (5, 4, 24, 15, 5)
    assert meter.sources == {"codex"}


def test_http_transports_store_only_usage_from_the_top_level(tmp_path):
    codex = CodexClient(CodexConfig(mode="api", project_workspace=str(tmp_path)))
    agent = HTTPAgentClient(AgentHTTPConfig(base_url="https://example.invalid"))
    memory = HTTPAgentClient(
        AgentHTTPConfig(base_url="https://example.invalid", model="archatlas-memory")
    )
    usage = {
        "input_tokens": 50,
        "input_tokens_details": {"cached_tokens": 30},
        "output_tokens": 7,
    }
    generic = {
        "prompt_tokens": 25,
        "prompt_tokens_details": {"cached_tokens": 3},
        "completion_tokens": 5,
    }
    with (
        patch(
            "httpx.post",
            side_effect=[
                response(usage),
                response(generic),
                response(None),
                httpx.ReadTimeout("fixture"),
            ],
        ),
        patch("httpx.Client.post", return_value=response(generic)),
        usage_meter.collect() as meter,
    ):
        assert codex.execute("fixture").success
        assert agent.execute("fixture").success
        assert agent.execute("fixture").success
        assert not agent.execute("fixture").success
        assert memory.execute(
            "fixture", session_ctx=SessionContext(memory_envelope={"test": True})
        ).success
    assert counts(meter) == (5, 2, 100, 36, 17)
    assert meter.sources == {"codex", "http"}
    assert "synthetic text" not in repr(meter)


def test_deepseek_tracks_cache_and_fee_evidence_on_failed_replies(tmp_path):
    provider = DeepSeekProvider(SimpleNamespace(path=tmp_path / "fixture"))
    usage = {
        "prompt_tokens": 80,
        "completion_tokens": 5,
        "total_tokens": 85,
        "prompt_cache_hit_tokens": 50,
        "prompt_cache_miss_tokens": 30,
    }
    with (
        patch.object(provider, "credential", return_value="synthetic-private"),
        patch("httpx.post", side_effect=[response(usage, 429), response(usage)]),
        usage_meter.collect() as meter,
    ):
        with pytest.raises(LoopError):
            provider.complete(FLASH, [], monotonic() + 10)
        assert (
            provider.complete(FLASH, [], monotonic() + 10)["content"]
            == "synthetic text"
        )
        with pytest.raises(LoopError):
            provider.complete(FLASH, [], monotonic() - 1)
    assert counts(meter) == (2, 0, 160, 100, 10)
    assert meter.sources == {"deepseek"}
    assert "synthetic" not in repr(meter)
