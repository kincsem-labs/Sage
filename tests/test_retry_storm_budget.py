"""Regression pins for the commissioned retry-storm reliability fix (audit F7).

Three stacked retry layers (client transport retries, structured-output
repairs, tool generate_* retries) multiplied with NO backoff and NO per-turn
wall-clock bound: a wedged upstream burned minutes per turn with the UI
showing nothing. Fix scope (backend only, this wave):

(a) core.py transport-retry loop: exponential backoff + jitter between
    attempts on the retry `continue` paths from #45/#49 (silent-empty
    retry, stream-truncated retry, transport-failure retry).
(b) turn.py: per-turn wall-clock budget checked BETWEEN tool-loop
    iterations; an overrun stops iterating and ends the turn through the
    EXISTING ProviderError terminal path (the same visible error event a
    mid-stream timeout produces) -- no new frontend event.
(c) happy path unchanged: a single-attempt stream still yields the exact
    same events.

Timing discipline: the backoff tests REPLACE core._sleep_retry_backoff with
a recording stub and pin core._retry_rng to a fixed jitter factor, so no
test here ever sleeps real seconds. The budget test installs a NEGATIVE
budget constant, so the deadline trips deterministically after the first
tool-calling iteration without waiting out the 300s default.

All seams are patched with raising=False so these tests fail cleanly
(assertion, not AttributeError) against pre-fix main -- the red-before
evidence lives in the PR body.
"""
from __future__ import annotations

import asyncio

import pytest

import app.llm.client.core as core_module
import app.services.sessions.turn as turn_module
from app.llm.base import StreamChunk
from app.llm.client.config import OllamaClientConfig
from app.llm.client.core import SageOllamaClient
from app.services.sessions import SessionService
from tests.fakes.fake_llm import FakeLLM


def _make_client(max_retries: int = 3) -> SageOllamaClient:
    cfg = OllamaClientConfig(
        host="http://stub.invalid",
        model="stub",
        streaming=False,
        max_retries=max_retries,
        request_timeout=0.05,
    )
    return SageOllamaClient(cfg)


class _FailingTransport:
    """Stub transport whose every chat() dies with a transport-class error."""

    def __init__(self, error: Exception) -> None:
        self.error = error
        self.calls = 0

    async def chat(self, **kwargs):
        self.calls += 1
        raise self.error


class _FixedRng:
    """Deterministic stand-in for random.Random: jitter factor pinned."""

    def __init__(self, value: float) -> None:
        self._value = value

    def random(self) -> float:
        return self._value


def _capture_backoff(monkeypatch) -> list[float]:
    """Record every backoff sleep the retry loop takes.

    Stubs asyncio.sleep (the REAL seam -- the scheduling + jitter logic in
    _sleep_retry_backoff still runs, so the test exercises production math)
    and pins _retry_rng to a fixed 0.5 -> jitter multiplier exactly 1.0 ->
    recorded values are the raw exponential schedule (0.5s, 1.0s, 2.0s,
    ... capped). Nothing here ever sleeps real seconds.
    """
    sleeps: list[float] = []

    async def fake_sleep(seconds: float, *args, **kwargs) -> None:
        sleeps.append(float(seconds))

    monkeypatch.setattr(asyncio, "sleep", fake_sleep, raising=False)
    monkeypatch.setattr(core_module, "_retry_rng", _FixedRng(0.5), raising=False)
    return sleeps


async def _collect(agen) -> list:
    return [item async for item in agen]


async def _never_disconnected() -> bool:
    return False


# --------------------------------------------------------------------------
# (a) transport-retry backoff + jitter, #49 path (transport failure class)
# --------------------------------------------------------------------------


def test_transport_retry_waits_an_exponential_jittered_gap(monkeypatch):
    # Pre-fix: the retry loop continued straight into the next attempt with
    # no pause, so a wedged upstream was hammered back-to-back. Post-fix:
    # 4 attempts -> 3 retry pauses on the 0.5s-doubling schedule, and the
    # #49 classification/terminal-chunk semantics are byte-identical.
    client = _make_client(max_retries=4)
    stub = _FailingTransport(ConnectionRefusedError(111, "Connection refused"))

    async def fake_next():
        return stub, "stub"

    client._next_client = fake_next

    async def scenario():
        sleeps = _capture_backoff(monkeypatch)
        events = await _collect(client.chat_stream([], None))
        return events, sleeps

    events, sleeps = asyncio.run(scenario())
    assert stub.calls == 4, "retry accounting changed: every attempt must still burn"
    assert sleeps == [
        pytest.approx(0.5),
        pytest.approx(1.0),
        pytest.approx(2.0),
    ], f"expected exponential gap between attempts, got {sleeps}"
    assert all(b > a for a, b in zip(sleeps, sleeps[1:])), "gaps must increase"
    # #49 semantics preserved: transport failure still classified, still
    # ends on the visible terminal error chunk
    terminal = events[-1]
    assert terminal.done and terminal.finish_reason == "error"
    assert (terminal.raw or {}).get("code") == "connection"


# --------------------------------------------------------------------------
# (a') same backoff on the two #45 retry-continue paths
# --------------------------------------------------------------------------


def test_silent_empty_retry_gaps_are_backed_off(monkeypatch):
    # #45 path: attempt finishes silent-empty; each burn-a-retry continue
    # must now take an exponential pause first. Semantics unchanged: all
    # attempts burn, turn still ends on the terminal error chunk.
    client = _make_client(max_retries=3)

    async def scenario():
        sleeps = _capture_backoff(monkeypatch)
        calls = {"n": 0}

        async def fake_run_attempt(**kwargs):
            calls["n"] += 1
            yield StreamChunk(content="", done=True, finish_reason="length")

        client._run_attempt = fake_run_attempt
        events = await _collect(client.chat_stream([], None))
        return events, sleeps, calls["n"]

    events, sleeps, attempts = asyncio.run(scenario())
    assert attempts == 3
    assert sleeps == [pytest.approx(0.5), pytest.approx(1.0)], (
        f"expected backed-off gaps between silent-empty retries, got {sleeps}"
    )
    assert events[-1].done and events[-1].finish_reason == "error"


def test_truncated_stream_retry_gaps_are_backed_off(monkeypatch):
    # #45 path: the attempt's stream closes without relaying a done chunk
    # (upstream dropped mid-generation); the burn-a-retry continue must
    # pause exponentially before trying again.
    client = _make_client(max_retries=3)

    async def scenario():
        sleeps = _capture_backoff(monkeypatch)
        calls = {"n": 0}

        async def fake_run_attempt(**kwargs):
            calls["n"] += 1
            yield StreamChunk(content="half a sentence", done=False)
            # generator ends here: no done chunk, no exception

        client._run_attempt = fake_run_attempt
        events = await _collect(client.chat_stream([], None))
        return events, sleeps, calls["n"]

    events, sleeps, attempts = asyncio.run(scenario())
    assert attempts == 3
    assert sleeps == [pytest.approx(0.5), pytest.approx(1.0)], (
        f"expected backed-off gaps between truncated-stream retries, got {sleeps}"
    )
    assert events[-1].done and events[-1].finish_reason == "error"


def test_backoff_schedule_shape_and_cap(monkeypatch):
    # Direct pin on the schedule: 0.5s base doubling, capped at 8s, with
    # the jitter factor pinned to 1.0 so the values are exact.
    monkeypatch.setattr(core_module, "_retry_rng", _FixedRng(0.5), raising=False)
    got = [core_module._retry_backoff_seconds(k) for k in range(6)]
    assert got == [pytest.approx(x) for x in (0.5, 1.0, 2.0, 4.0, 8.0, 8.0)]


# --------------------------------------------------------------------------
# (b) per-turn wall-clock budget between tool-loop iterations
# --------------------------------------------------------------------------


def _scripted_web_search(monkeypatch) -> None:
    """Keep the tool loop hermetic: web_search never touches the network."""

    async def fake_search(base_url, query, max_results=5):
        return [{"title": "t", "url": "https://example.com", "content": "c"}]

    monkeypatch.setattr("app.services.web_search.search_web", fake_search)


def test_turn_budget_stops_tool_loop_with_visible_terminal_error(
    conn, settings, monkeypatch
):
    # Budget tripped mid-loop: the turn must STOP iterating (exactly ONE
    # model stream) and end through the existing ProviderError terminal
    # path -> a visible SSE error event. Pre-F7-amendment there is no
    # budget at all: the loop grinds on and the turn ends 'done'.
    #
    # Liveness-era semantics (M1 commission): the F7 gate now measures
    # PROVIDER SILENCE, not elapsed work -- an actively-emitting provider
    # is never killed ('took too long' false-timeouts were the prod bug).
    # The flat budget remains authoritative as the anti-grind backstop
    # ONLY where the app-side idle watchdog is disabled, which is the
    # regime this pin exercises. Active-turn liveness is pinned in
    # tests/test_turn_budget_liveness.py.
    _scripted_web_search(monkeypatch)
    blind = settings.model_copy(update={"stream_idle_timeout": 0.0})
    monkeypatch.setattr(
        turn_module, "_TURN_WALL_CLOCK_BUDGET_SECONDS", -1.0, raising=False
    )
    service = SessionService(conn, blind)
    session = service.create(
        goal="learn recursion", file_ids=[], grounding_mode="grounded"
    )
    fake_llm = FakeLLM()
    fake_llm.script_tool_events(
        [
            {
                "type": "tool_call",
                "name": "web_search",
                "arguments": {"query": "recursion basics"},
                "id": "call_1",
            },
        ]
    )

    events = asyncio.run(
        _collect(
            service.turn(
                session.id,
                "Explain recursion",
                client_msg_id="c1",
                llm=fake_llm,
                is_disconnected=_never_disconnected,
            )
        )
    )

    errors = [e for e in events if e["type"] == "error"]
    assert errors, f"no visible terminal error event; events={[e['type'] for e in events]}"
    assert errors[-1]["code"] == "timeout"
    stream_calls = [c for c in fake_llm.calls if c.get("kind") == "stream"]
    assert len(stream_calls) == 1, (
        f"tool loop kept iterating past the budget ({len(stream_calls)} streams)"
    )
    # the existing terminal path means NO done event rides along after the error
    assert not any(e["type"] == "done" for e in events)


def test_turn_budget_does_not_fire_on_a_fast_healthy_turn(conn, settings, monkeypatch):
    # Guard pin: with the default (huge) budget a normal tool-then-text turn
    # runs to completion exactly as before -- done event, no error event.
    _scripted_web_search(monkeypatch)
    service = SessionService(conn, settings)
    session = service.create(
        goal="learn recursion", file_ids=[], grounding_mode="grounded"
    )
    fake_llm = FakeLLM()
    fake_llm.script_tool_events(
        [
            {
                "type": "tool_call",
                "name": "web_search",
                "arguments": {"query": "recursion basics"},
                "id": "call_1",
            },
            {"type": "delta", "delta": "Recursion is self-reference."},
        ]
    )

    events = asyncio.run(
        _collect(
            service.turn(
                session.id,
                "Explain recursion",
                client_msg_id="c1",
                llm=fake_llm,
                is_disconnected=_never_disconnected,
            )
        )
    )

    assert not any(e["type"] == "error" for e in events)
    types = [e["type"] for e in events]
    assert types[0] == "meta"
    assert types[-1] == "done"


# --------------------------------------------------------------------------
# (c) happy path unchanged
# --------------------------------------------------------------------------


def test_single_attempt_turn_emits_identical_event_sequence(conn, settings):
    # Pin: one clean stream, no tools demanded -> the exact event sequence
    # (meta, one delta per word, done). No resets, no errors, no extra
    # emissions from the new backoff/budget machinery.
    service = SessionService(conn, settings)
    session = service.create(
        goal="learn recursion", file_ids=[], grounding_mode="grounded"
    )
    fake_llm = FakeLLM()  # default script: "A default fake answer." (4 words)

    events = asyncio.run(
        _collect(
            service.turn(
                session.id,
                "hello",
                client_msg_id="c1",
                llm=fake_llm,
                is_disconnected=_never_disconnected,
            )
        )
    )

    types = [e["type"] for e in events]
    assert types == ["meta"] + ["delta"] * 4 + ["done"], types
    assert not any(e["type"] in ("reset", "error") for e in events)