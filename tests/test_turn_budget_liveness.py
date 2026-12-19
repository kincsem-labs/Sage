"""Regression pins: the turn wall-clock budget is LIVENESS-AWARE (M1).

The F7 flat wall clock (``_TURN_WALL_CLOCK_BUDGET_SECONDS = 300``) measured
elapsed time from generation start and killed the turn outright once it
passed -- regardless of whether the provider was demonstrably ALIVE. A
legitimate long generation (a figure routinely takes 180-230s; a full teach
turn with prose + figure + retries exceeds 300s) was therefore aborted
mid-flight with the false "This reply took too long to generate." error.
Exactly what happened in prod (Brent's teach turn).

Fix semantics pinned here:

(a) ACTIVE turns complete. While the stream emits deltas / tool events (or
    the app emits progress frames while a tool runs), the deadline extends:
    only genuine provider SILENCE beyond the idle-watchdog window ends the
    turn. An active turn that runs well past 300s must reach its done event
    with NO error event.
(b) SILENT turns still die. A stream that produces no item at all ends
    through the EXISTING error path -- the B2-backend idle watchdog
    (StreamIdleError -> visible SSE error event) -- untouched by the fix.
(c) The flat budget keeps its QA-L3b/F7 role as the SILENCE backstop: with
    the app-side watchdog disabled (stream_idle_timeout <= 0) a tool loop
    that goes silent between iterations still stops on the flat budget
    instead of grinding forever.
(d) Public error envelope + SSE event shapes unchanged: same codes
    ("timeout"), same message constants, no new wire format.

Timing discipline: tests (a)/(f) drive a FAKE monotonic clock via
monkeypatch of the ``time`` module reference inside turn.py, so nothing
sleeps real seconds while simulated time crosses the 300s/120s windows
deterministically. Test (b) uses a scaled-down real idle window (0.2s).
All seams are patched with raising=False so these tests fail cleanly
(assertion, not AttributeError) against pre-fix main -- the red-before
evidence is the two ACTIVE-turn tests erroring with the false timeout.
"""
from __future__ import annotations

import asyncio


import app.services.sessions.turn as turn_module
from app.config import Settings
from app.services.sessions import SessionService
from app.services.sessions.session import GHOST_SWEEP_GRACE_SECONDS
from tests.fakes.fake_llm import FakeLLM


class _FakeClock:
    """Drop-in replacement for the ``time`` module inside turn.py.

    monotonic() reads a settable value so tests can jump simulated time;
    every other attribute forwards to the real module (nothing else in
    turn.py touches time, but forwarding keeps the stub honest).
    """

    def __init__(self, start: float = 1_000.0) -> None:
        self._now = start

    def monotonic(self) -> float:
        return self._now

    def advance(self, seconds: float) -> None:
        self._now += seconds

    def __getattr__(self, name):
        import time as _real_time

        return getattr(_real_time, name)


async def _collect(agen) -> list:
    return [item async for item in agen]


async def _never_disconnected() -> bool:
    return False


def _scripted_web_search(monkeypatch) -> None:
    """Keep the tool loop hermetic: web_search never touches the network."""

    async def fake_search(base_url, query, max_results=5):
        return [{"title": "t", "url": "https://example.com", "content": "c"}]

    monkeypatch.setattr("app.services.web_search.search_web", fake_search)


# ---------------------------------------------------------------------------
# (a) an ACTIVE turn far past the flat budget must COMPLETE
# ---------------------------------------------------------------------------


def test_active_long_turn_completes_past_flat_budget(conn, settings, monkeypatch):
    # Simulated timeline (fake monotonic clock; no real sleeping):
    #   t=0     iteration 1 streams a web_search tool_call
    #   t=0..   the tool RUNS for 320 simulated seconds while the turn's
    #           wait loop keeps polling: progress ticks fire every
    #           _PROGRESS_TICK_SECONDS of REAL wait and each observed poll
    #           advances the fake clock alongside (prod equivalence: a live
    #           tool == live wire traffic via progress frames).
    #   t=320   iteration 2 streams the closing deltas (> the 300s flat
    #           budget). Pre-fix: the between-iteration gate sees elapsed
    #           320 >= 300 and raises ProviderError('timeout', 'This reply
    #           took too long...'). Post-fix: the last observable activity
    #           was moments ago in liveness terms (< idle window), so the
    #           turn continues and completes.
    _scripted_web_search(monkeypatch)
    clock = _FakeClock()
    monkeypatch.setattr(turn_module, "time", clock, raising=False)
    # compress the real tick window so the wait loop observes ticks inside
    # this test's sub-second real runtime (wire semantics identical)
    monkeypatch.setattr(turn_module, "_PROGRESS_TICK_SECONDS", 0.05, raising=False)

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
        ]
    )
    fake_llm.script_tool_events(
        [
            {"type": "delta", "delta": "Recursion is "},
            {"type": "delta", "delta": "self-reference."},
        ]
    )

    # The ONE tool call burns 320 simulated seconds without real sleep:
    # advance the fake clock in slices while yielding honestly to the loop,
    # so the wait loop's real-time tick window expires mid-tool and progress
    # frames ride the wire exactly as they do in prod.
    original_execute = turn_module.execute_tool

    async def slow_tool(name, arguments, ctx):
        result = await original_execute(name, arguments, ctx)
        for _ in range(32):
            clock.advance(10.0)
            await asyncio.sleep(0.005)
        return result

    monkeypatch.setattr(turn_module, "execute_tool", slow_tool, raising=False)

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

    types = [e["type"] for e in events]
    errors = [e for e in events if e["type"] == "error"]
    assert not errors, (
        f"an ACTIVE turn past the flat budget must not be killed: errors={errors}"
    )
    assert types[-1] == "done", f"turn did not complete: {types}"
    # the turn really did run past the old flat budget in simulated time
    assert (
        clock.monotonic() - 1_000.0 > turn_module._TURN_WALL_CLOCK_BUDGET_SECONDS
    ), "test no longer exercises the >300s regime"
    # progress frames demonstrably rode the wire during the tool window
    progress = [e for e in events if e["type"] == "progress"]
    assert progress, "expected progress frames during the long tool window"
    assert all(e.get("stage") == "tool" for e in progress)


# ---------------------------------------------------------------------------
# (f) a multi-round ACTIVE teach turn past 300s completes (Brent's shape)
# ---------------------------------------------------------------------------


def test_multi_round_active_teach_turn_completes_past_flat_budget(
    conn, settings, monkeypatch
):
    # The prod failure shape: prose + tool rounds + retries accumulate past
    # 300s while the provider keeps emitting. Each modeled round consumes
    # 80 simulated seconds of generation (advanced on the fake clock after
    # the round's last delta/tool event), then the next round starts. Four
    # web_search rounds + a closing text round = 400s total, with a gap of
    # only 80s (< the 120s idle window) between any two observable events.
    # Pre-fix: the gate fires on round 5 (elapsed 320 >= 300) -> false
    # "took too long" error. Post-fix: continuity of activity carries the
    # turn to done.
    _scripted_web_search(monkeypatch)
    clock = _FakeClock()
    monkeypatch.setattr(turn_module, "time", clock, raising=False)

    service = SessionService(conn, settings)
    session = service.create(
        goal="learn recursion", file_ids=[], grounding_mode="grounded"
    )

    round_chunk = 80.0

    class _SlowRoundsLLM(FakeLLM):
        async def stream_chat(self, messages, **kwargs):
            async for item in FakeLLM.stream_chat(self, messages, **kwargs):
                yield item
            # the round's generation took this long; record it on the clock
            clock.advance(round_chunk)

    fake_llm = _SlowRoundsLLM()
    for index in range(4):
        fake_llm.script_tool_events(
            [
                {
                    "type": "tool_call",
                    "name": "web_search",
                    "arguments": {"query": f"recursion aspect {index}"},
                    "id": f"call_{index}",
                },
            ]
        )
    fake_llm.script_tool_events([{"type": "delta", "delta": "Recursion is self-reference."}])

    events = asyncio.run(
        _collect(
            service.turn(
                session.id,
                "Teach me recursion thoroughly",
                client_msg_id="c1",
                llm=fake_llm,
                is_disconnected=_never_disconnected,
            )
        )
    )

    types = [e["type"] for e in events]
    errors = [e for e in events if e["type"] == "error"]
    assert not errors, (
        f"a continuously ACTIVE teach turn must not be killed: errors={errors}"
    )
    assert types[-1] == "done", f"turn did not complete: {types}"
    assert clock.monotonic() - 1_000.0 > turn_module._TURN_WALL_CLOCK_BUDGET_SECONDS
    stream_calls = [c for c in fake_llm.calls if c.get("kind") == "stream"]
    assert len(stream_calls) == 5, f"all five rounds must run, got {len(stream_calls)}"


# ---------------------------------------------------------------------------
# (b) a truly SILENT turn still ends via the existing error path
# ---------------------------------------------------------------------------


def test_silent_turn_still_ends_on_existing_error_path(conn, settings):
    # The stream yields NOTHING and hangs. The B2-backend idle watchdog
    # (default 120s window) must end the turn through the SAME StreamIdleError
    # -> visible SSE error event as before. Real time here is bounded by the
    # idle window scaled down via model_copy (0.2s keeps the test fast
    # without touching production defaults).
    quiet = settings.model_copy(update={"stream_idle_timeout": 0.2})
    service = SessionService(conn, quiet)
    session = service.create(
        goal="learn recursion", file_ids=[], grounding_mode="grounded"
    )

    class _SilentLLM(FakeLLM):
        async def stream_chat(self, messages, **kwargs):
            self.calls.append({"kind": "stream", "messages": list(messages)})
            cancel = kwargs.get("cancel_event")
            if cancel is not None:
                await cancel.wait()  # hang until a Stop press wakes us
            else:
                await asyncio.sleep(3600)
            return
            yield  # pragma: no cover (marker: async generator)

    events = asyncio.run(
        _collect(
            service.turn(
                session.id,
                "Explain recursion",
                client_msg_id="c1",
                llm=_SilentLLM(),
                is_disconnected=_never_disconnected,
            )
        )
    )

    errors = [e for e in events if e["type"] == "error"]
    assert errors, f"silent turn produced no error event: {[e['type'] for e in events]}"
    err = errors[-1]
    # exact pre-existing envelope: code timeout, the B2 message, not retryable
    assert err["code"] == "timeout"
    assert err["message"] == turn_module._STREAM_IDLE_MESSAGE
    assert err["retryable"] is False
    assert not any(e["type"] == "done" for e in events)


# ---------------------------------------------------------------------------
# (c) flat budget survives as the SILENCE backstop when the watchdog is off
# ---------------------------------------------------------------------------


def test_silent_tool_loop_stops_on_flat_budget_when_watchdog_disabled(
    conn, settings, monkeypatch
):
    # stream_idle_timeout=0 disables the app-side watchdog (documented escape
    # hatch). Between-iteration silence must then fall back to the FLAT
    # budget so a dead loop cannot grind forever: exactly ONE stream call,
    # terminal 'timeout' error, no done. This preserves the QA-L3b/F7
    # guarantee under liveness semantics: the budget bounds SILENCE now, not
    # productive work.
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
    assert errors, f"no terminal error: {[e['type'] for e in events]}"
    assert errors[-1]["code"] == "timeout"
    stream_calls = [c for c in fake_llm.calls if c.get("kind") == "stream"]
    assert len(stream_calls) == 1, (
        f"loop kept iterating into silence ({len(stream_calls)} streams)"
    )
    assert not any(e["type"] == "done" for e in events)


# ---------------------------------------------------------------------------
# (d) guards: grace-window invariant
# ---------------------------------------------------------------------------


def test_grace_window_still_exceeds_turn_budget():
    """The ghost-row sweep cutoff must sit safely above BOTH the flat budget
    and the liveness windows so a live turn's marker row can never be swept
    underneath it mid-generation."""
    assert GHOST_SWEEP_GRACE_SECONDS > turn_module._TURN_WALL_CLOCK_BUDGET_SECONDS
    # the liveness window reuses the stream idle watchdog setting; its
    # documented default must also stay under the sweep grace
    assert Settings().stream_idle_timeout < GHOST_SWEEP_GRACE_SECONDS