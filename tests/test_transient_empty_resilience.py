"""Regression pins: transient-empty resilience (M3 commission).

Live prod repro (operator chess probe session): a grading turn answered
'1: D; 2: C' and died with the visible 'The model returned an empty
response.' while probe cards were mounting -- a SINGLE transient provider
empty surfaced straight to the learner. Limit-suite run 21 measured the
same provider-empty class as recurring external flakiness (run 20 clean
on the identical tree): users must not pay for those.

Fix semantics pinned here:

(a) A burst of consecutive provider empties is retried against a DEDICATED
    larger budget (``empty_response_max_retries``, default 6 > transport
    default 3) with the existing exponential backoff; a good completion
    inside that window ends the stream cleanly -- NO terminal error chunk
    and NO raised ProviderError reaches the client.
(b) Exhaustion beyond the dedicated budget still terminates through the
    EXISTING single error path, exactly once, with the SAME stable
    envelope (code 'upstream', message 'The model returned an empty
    response.') -- no new wire format, no duplicate terminal signals.
(c) Non-empty failure classes (truncated stream, transport failure,
    provider error, rate limit) keep their existing ``max_retries``
    budget and backoff schedules UNCHANGED (pinned by the F7/F1 suites);
    this commission widens only the empty-completion class.
(d) Wire truth when earlier attempts streamed PARTIAL text before a fatal
    empty (documented for the FE lane's duplicate-bubble work): the
    consumer receives attempt 1's content deltas, then exactly ONE
    {"type": "reset"} frame invalidating the stale bubble, then exactly
    ONE terminal signal (ProviderError -> turn.py's single visible SSE
    error event). Never two terminal events, never a persisted stale
    partial alongside the error.

Timing discipline mirrors tests/test_retry_storm_budget.py: asyncio.sleep
is stubbed and _retry_rng pinned, so no test here sleeps real seconds.
All new seams are patched with raising=False so these tests fail cleanly
(assertion, not AttributeError) against pre-fix main -- the red-before
evidence is the budget-exhaustion/attempts-count assertions.
"""
from __future__ import annotations

import asyncio

import pytest

import app.llm.client.core as core_module
from app.config import Settings
from app.errors import ProviderError
from app.llm.base import StreamChunk
from app.llm.client.config import OllamaClientConfig
from app.llm.client.core import SageOllamaClient


def _make_client(
    *,
    max_retries: int = 3,
    empty_response_max_retries: int | None = None,
) -> SageOllamaClient:
    kwargs: dict = {}
    if empty_response_max_retries is not None:
        kwargs["empty_response_max_retries"] = empty_response_max_retries
    cfg = OllamaClientConfig(
        host="http://stub.invalid",
        model="stub",
        streaming=False,
        max_retries=max_retries,
        request_timeout=0.05,
        **kwargs,
    )
    return SageOllamaClient(cfg)


async def _collect(agen) -> list[StreamChunk]:
    return [chunk async for chunk in agen]


class _FixedRng:
    """Deterministic stand-in for random.Random: jitter factor pinned."""

    def __init__(self, value: float) -> None:
        self._value = value

    def random(self) -> float:
        return self._value


def _capture_backoff(monkeypatch) -> list[float]:
    """Record backoff sleeps without real waiting (house-style seam)."""
    sleeps: list[float] = []

    async def fake_sleep(seconds: float, *args, **kwargs) -> None:
        sleeps.append(float(seconds))

    monkeypatch.setattr(asyncio, "sleep", fake_sleep, raising=False)
    monkeypatch.setattr(core_module, "_retry_rng", _FixedRng(0.5), raising=False)
    return sleeps


def _script_runs(scripted: list) -> tuple[list, dict]:
    """Wire a scripted _run_attempt; returns (collector, call-counter)."""
    calls = {"n": 0}

    async def fake_run_attempt(**kwargs):
        calls["n"] += 1
        plan = scripted[min(calls["n"], len(scripted)) - 1]
        # single-chunk / bare-exception plans normalize to one-item lists
        if not isinstance(plan, (list, tuple)):
            plan = [plan]
        for item in plan:
            if isinstance(item, BaseException):
                raise item
            yield item

    return fake_run_attempt, calls


# ---------------------------------------------------------------------------
# (a) N consecutive empties, then a good completion: NO terminal error
# ---------------------------------------------------------------------------


def test_empty_burst_then_good_completion_never_surfaces_error(monkeypatch):
    # Dedicated budget 6 (transport default 3): four transient empties
    # followed by a good completion must end cleanly. PRE-FIX the shared
    # budget (max_retries=3) killed the turn with the visible 'empty
    # response' error on the third attempt -- the exact prod failure.
    client = _make_client(max_retries=3, empty_response_max_retries=6)
    sleeps = _capture_backoff(monkeypatch)

    empty = StreamChunk(content="", done=True, finish_reason="length")
    good = [
        StreamChunk(content="graded: ", done=False),
        StreamChunk(content="1 correct.", done=True, finish_reason="stop"),
    ]
    scripted = [empty, empty, empty, empty, good]
    fake_run, calls = _script_runs(scripted)
    client._run_attempt = fake_run

    async def scenario():
        return await _collect(client.chat_stream([], None))

    events = asyncio.run(scenario())
    assert calls["n"] == 5, (
        f"expected the empty burst + good completion (5 attempts), got {calls['n']}"
    )
    assert not any(c.done and c.finish_reason == "error" for c in events), (
        f"a recovered empty burst must not surface an error: {events}"
    )
    assert events[-1].done and events[-1].finish_reason == "stop"
    assert "".join(c.content for c in events) == "graded: 1 correct."
    # the existing exponential backoff still paces the empty retries
    assert sleeps == [pytest.approx(x) for x in (0.5, 1.0, 2.0, 4.0)], sleeps


def test_wrapper_level_empty_burst_raises_nothing_and_streams_deltas(monkeypatch):
    # Same recovery seen through the turn.py-facing wrapper (stream_chat):
    # plain string deltas flow, no reset frames (nothing was shown before
    # the good attempt), and NO ProviderError is raised -- the grading turn
    # finishes instead of dying mid-flight.
    client = _make_client(max_retries=3, empty_response_max_retries=6)
    _capture_backoff(monkeypatch)

    empty = StreamChunk(content="", done=True, finish_reason="length")
    good = [
        StreamChunk(content="answer ", done=False),
        StreamChunk(content="text", done=True, finish_reason="stop"),
    ]
    scripted = [empty, empty, empty, good]
    fake_run, calls = _script_runs(scripted)
    client._run_attempt = fake_run

    async def scenario():
        items = []
        async for item in client.stream_chat([{"role": "user", "content": "hi"}]):
            items.append(item)
        return items

    items = asyncio.run(scenario())  # raises ProviderError pre-fix
    assert calls["n"] == 4
    assert items == ["answer ", "text"], items


# ---------------------------------------------------------------------------
# (b) exhaustion beyond the dedicated budget: existing path, exactly once
# ---------------------------------------------------------------------------


def test_exhaustion_beyond_empty_budget_terminates_exactly_once(monkeypatch):
    # Dedicated budget 4, all attempts silent-empty: the stream ends through
    # the EXISTING single terminal error chunk, exactly once, same stable
    # envelope. PRE-FIX: attempts stopped at max_retries=3, so the
    # attempts-count assertion is the red-before discriminator.
    client = _make_client(max_retries=3, empty_response_max_retries=4)
    sleeps = _capture_backoff(monkeypatch)

    empty = StreamChunk(content="", done=True, finish_reason="length")
    fake_run, calls = _script_runs([empty])
    client._run_attempt = fake_run

    events = asyncio.run(_collect(client.chat_stream([], None)))
    assert calls["n"] == 4, (
        f"dedicated empty budget must burn to exhaustion, got {calls['n']} attempts"
    )
    terminals = [c for c in events if c.done]
    assert len(terminals) == 1, f"exactly one terminal signal required: {events}"
    err = terminals[0]
    assert err.finish_reason == "error"
    raw = err.raw or {}
    assert raw.get("code") == "upstream"
    assert raw.get("error") == "The model returned an empty response."
    assert not any(c.reset for c in events)
    assert sleeps == [pytest.approx(x) for x in (0.5, 1.0, 2.0)], sleeps


def test_wrapper_level_exhaustion_raises_single_provider_error(monkeypatch):
    client = _make_client(max_retries=3, empty_response_max_retries=4)
    _capture_backoff(monkeypatch)
    empty = StreamChunk(content="", done=True, finish_reason="length")
    fake_run, calls = _script_runs([empty])
    client._run_attempt = fake_run

    async def scenario():
        try:
            async for _item in client.stream_chat(
                [{"role": "user", "content": "hi"}]
            ):
                pass
        except ProviderError as exc:
            return exc
        return None

    exc = asyncio.run(scenario())
    assert exc is not None, "exhausted empty budget must surface via the existing raise"
    assert exc.code == "upstream"
    assert exc.message == "The model returned an empty response."
    assert calls["n"] == 4


# ---------------------------------------------------------------------------
# (c) non-empty classes keep the OLD budget (scope guard)
# ---------------------------------------------------------------------------


def test_truncated_and_transport_classes_do_not_use_the_empty_budget():
    # Dedicated empty budget 6 must NOT widen truncated-stream retries:
    # max_retries=3 still bounds them exactly (F1 pin shape preserved).
    client = _make_client(max_retries=3, empty_response_max_retries=6)

    async def scenario():
        async def fake_run_attempt(**kwargs):
            calls["n"] += 1
            yield StreamChunk(content="half a sentence", done=False)
            # generator ends here: no done chunk, no exception

        calls = {"n": 0}
        client._run_attempt = fake_run_attempt
        events = await _collect(client.chat_stream([], None))
        return events, calls["n"]

    events, attempts = asyncio.run(scenario())
    assert attempts == 3, (
        f"truncated class must stay on max_retries, got {attempts} attempts"
    )
    assert events[-1].done and events[-1].finish_reason == "error"


# ---------------------------------------------------------------------------
# (d) wire truth after partial content (FE-lane documentation)
# ---------------------------------------------------------------------------


def test_partial_then_fatal_empty_wire_sequence_is_delta_reset_single_error(
    monkeypatch,
):
    # Attempt 1 shows partial prose then stalls (provider error); later
    # attempts come back silent-empty until the dedicated budget is spent.
    # Frames the consumer MUST see, in order: attempt 1's content deltas,
    # exactly ONE reset frame invalidating the stale bubble, then exactly
    # ONE terminal signal. Documented for the FE duplicate-bubble work.
    client = _make_client(max_retries=3, empty_response_max_retries=4)
    _capture_backoff(monkeypatch)

    partial_stall = [
        StreamChunk(content="partial answer the user saw", done=False),
        ProviderError("timeout", "stalled"),
    ]
    empty = StreamChunk(content="", done=True, finish_reason="length")
    scripted = [partial_stall, empty, empty]
    fake_run, calls = _script_runs(scripted)
    client._run_attempt = fake_run

    async def scenario():
        items = []
        error = None
        try:
            async for item in client.stream_chat(
                [{"role": "user", "content": "hi"}]
            ):
                items.append(item)
        except ProviderError as exc:
            error = exc
        return items, error, calls["n"]

    items, error, attempts = asyncio.run(scenario())
    assert error is not None and error.message == "The model returned an empty response."
    resets = [i for i in items if i == {"type": "reset"}]
    assert len(resets) == 1, f"exactly one invalidating reset expected: {items}"
    deltas = [i for i in items if isinstance(i, str)]
    assert deltas == ["partial answer the user saw"], (
        f"pre-reset text rides as deltas, then the reset clears it: {items}"
    )
    # order contract: the reset lands AFTER the stale deltas and BEFORE the
    # terminal signal (the raise) -- one error, never two
    assert attempts == 3 + 1, (
        "1 partial/stall attempt + empties up to the dedicated budget"
    )


# ---------------------------------------------------------------------------
# config plumbing pins
# ---------------------------------------------------------------------------


def test_settings_default_dedicated_empty_budget_above_transport_default():
    settings = Settings()
    assert settings.empty_response_max_retries > 3, (
        "dedicated empty budget must sit ABOVE the transport default (3)"
    )
    cfg = OllamaClientConfig.from_settings(settings)
    assert cfg.empty_response_max_retries == settings.empty_response_max_retries


def test_unset_dedicated_budget_follows_max_retries_legacy_semantics():
    # Direct dataclass construction (every pre-M3 test harness) must keep
    # the historical behaviour: empties burn the SHARED max_retries budget.
    cfg = OllamaClientConfig(host="http://stub.invalid", model="stub")
    assert cfg.empty_response_max_retries == 0
    assert core_module._empty_retry_budget(cfg) == cfg.max_retries