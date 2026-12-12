"""Opt-in, per-dispatch usage observations. Keep counters only, never provider content."""

from contextlib import contextmanager
from contextvars import ContextVar
from dataclasses import dataclass, field

# Bound provider-controlled counts before amounts are computed or persisted.
MAX_TOKENS = 1_000_000_000
_SOURCES = frozenset({"codex", "deepseek", "http"})


@dataclass(slots=True)
class Meter:
    calls: int = 0
    missing: int = 0
    input_tokens: int = 0
    cached_tokens: int = 0
    output_tokens: int = 0
    sources: set[str] = field(default_factory=set)


_current = ContextVar("board_usage_meter", default=None)


def current() -> Meter | None:
    return _current.get()


@contextmanager
def collect():
    meter = Meter()
    token = _current.set(meter)
    try:
        yield meter
    finally:
        _current.reset(token)


def _counts(usage):
    if type(usage) is not dict:
        return None
    incoming = usage.get("input_tokens", usage.get("prompt_tokens"))
    outgoing = usage.get("output_tokens", usage.get("completion_tokens"))
    if any(
        type(n) is not int or not 0 <= n <= MAX_TOKENS for n in (incoming, outgoing)
    ):
        return None

    # Codex, Responses, Chat Completions and DeepSeek all include cache hits in input.
    hits = [
        usage[k]
        for k in ("cached_input_tokens", "prompt_cache_hit_tokens")
        if k in usage
    ]
    for key in ("input_tokens_details", "prompt_tokens_details"):
        details = usage.get(key, {})
        if type(details) is not dict:
            return None
        if "cached_tokens" in details:
            hits.append(details["cached_tokens"])
    cached = hits[0] if hits else 0
    if any(type(n) is not int or not 0 <= n <= incoming or n != cached for n in hits):
        return None
    # Reject contradictory aliases rather than choosing the cheaper observation.
    for key, expected in (
        ("prompt_tokens", incoming),
        ("completion_tokens", outgoing),
        ("prompt_cache_miss_tokens", incoming - cached),
        ("total_tokens", incoming + outgoing),
    ):
        if key in usage and (type(usage[key]) is not int or usage[key] != expected):
            return None
    return incoming, cached, outgoing


def begin(source):
    """Mark one attempt missing until exactly one valid terminal receipt is observed."""
    meter = current()
    if meter is None:
        return None
    meter.calls += 1
    meter.missing += 1
    if type(source) is not str or source not in _SOURCES:
        return None
    meter.sources.add(source)
    observed = False

    def finish(usage):
        nonlocal observed
        if observed:
            return
        observed = True
        counts = _counts(usage)
        if counts is None:
            return
        incoming, cached, outgoing = counts
        if (
            meter.input_tokens + incoming > MAX_TOKENS
            or meter.output_tokens + outgoing > MAX_TOKENS
        ):
            return
        meter.input_tokens += incoming
        meter.cached_tokens += cached
        meter.output_tokens += outgoing
        meter.missing -= 1

    return finish


def record(source, usage):
    if finish := begin(source):
        finish(usage)


def post(source, send, *args, **kwargs):
    """Observe the top-level HTTP receipt even if the caller rejects its reply format."""
    finish = begin(source)
    response = send(*args, **kwargs)
    if finish:
        try:
            payload = response.json()
        except (ValueError, TypeError, RecursionError, AttributeError):
            # Plain text and other responses without accounting data remain usable.
            return response
        if type(payload) is dict:
            finish(payload.get("usage"))
    return response
