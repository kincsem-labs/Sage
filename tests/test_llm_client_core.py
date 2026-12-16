from __future__ import annotations

"""Regression pins for the 2026-12-16 llm-pipeline audit fixes in app/llm/client/core.py.

F1: a turn must never end without a terminal signal -- the reset-then-silent-empty
    path (and any path where earlier attempts already streamed partial content)
    used to return silently, so the learner saw truncated prose and turn.py
    persisted nothing (done with message_id=None).
F2: cancel_inflight must not poison the next turn -- begin_inflight reused the
    cancelled entry's already-set Event, so a successor turn died with
    GenerationCancelled on its first chunk until the stale finally ran.
"""

import asyncio

from app.errors import GenerationCancelled, ProviderError
from app.llm.base import StreamChunk
from app.llm.client.config import OllamaClientConfig
from app.llm.client.core import SageOllamaClient


def _make_client(max_retries: int = 3) -> SageOllamaClient:
    cfg = OllamaClientConfig(
        host="http://stub.invalid",
        model="stub",
        streaming=False,
        max_retries=max_retries,
        request_timeout=0.05,
    )
    return SageOllamaClient(cfg)


async def _collect(agen) -> list[StreamChunk]:
    return [chunk async for chunk in agen]


# --------------------------------------------------------------------------
# F1: silent content loss after reset
# --------------------------------------------------------------------------


def test_reset_then_silent_empty_ends_with_visible_error():
    # attempt 1 streams partial prose then stalls; every retry after the reset
    # comes back silent-empty. Before the fix the generator returned silently
    # (no done/error chunk), so the learner saw truncated text and turn.py
    # persisted nothing. The turn must end on a terminal error chunk.
    client = _make_client(max_retries=3)

    async def scenario():
        async def fake_run_attempt(**kwargs):
            calls["n"] += 1
            if calls["n"] == 1:
                yield StreamChunk(content="partial answer the user saw", done=False)
                raise ProviderError("timeout", "stalled")
            yield StreamChunk(content="", done=True, finish_reason="length")

        calls = {"n": 0}
        client._run_attempt = fake_run_attempt
        events = []
        async for chunk in client.chat_stream([], None):
            events.append(chunk)
        return events, calls["n"]

    events, attempts = asyncio.run(scenario())
    terminal = [c for c in events if c.done]
    assert terminal, f"no terminal chunk emitted; events={events}"
    assert terminal[-1].finish_reason == "error"
    assert "empty response" in (terminal[-1].raw or {}).get("error", "")
    # the reset marker invalidating attempt 1's visible text must still fire
    assert any(c.reset for c in events), "reset marker missing after stall retry"
    # retry semantics intact: all attempts burned before giving up
    assert attempts == 3


def test_all_silent_empty_without_prior_content_still_errors():
    # pre-existing behaviour pin: no content ever shown -> retries burn,
    # final attempt silent -> terminal error, no stray reset markers
    client = _make_client(max_retries=2)

    async def scenario():
        calls = {"n": 0}

        async def fake_run_attempt(**kwargs):
            calls["n"] += 1
            yield StreamChunk(content="", done=True, finish_reason="length")

        client._run_attempt = fake_run_attempt
        events = await _collect(client.chat_stream([], None))
        return events, calls["n"]

    events, attempts = asyncio.run(scenario())
    assert attempts == 2
    assert len(events) == 1
    assert events[0].done and events[0].finish_reason == "error"
    assert not any(c.reset for c in events)


def test_clean_completion_returns_plain_done_chunk():
    # happy path pin: content + done(stop) ends the turn with that chunk and
    # nothing appended -- no spurious error, no trailing reset
    client = _make_client(max_retries=3)

    async def scenario():
        calls = {"n": 0}

        async def fake_run_attempt(**kwargs):
            calls["n"] += 1
            yield StreamChunk(content="hello ", done=False)
            yield StreamChunk(content="world", done=True, finish_reason="stop")

        client._run_attempt = fake_run_attempt
        events = await _collect(client.chat_stream([], None))
        return events, calls["n"]

    events, attempts = asyncio.run(scenario())
    assert attempts == 1
    assert [c.content for c in events] == ["hello ", "world"]
    assert events[-1].done and events[-1].finish_reason == "stop"
    assert all(c.finish_reason != "error" for c in events)


def test_partial_content_then_stream_cut_short_gets_terminal_error():
    # upstream can drop the connection mid-generation: the attempt's iterator
    # simply ends without a done chunk and without raising. Before the fix the
    # outer loop returned silently and the partial text was lost with no error.
    # Any path where partial content was shown must end on a terminal signal.
    client = _make_client(max_retries=3)

    async def scenario():
        calls = {"n": 0}

        async def fake_run_attempt(**kwargs):
            calls["n"] += 1
            yield StreamChunk(content="half a sentence", done=False)
            # generator just ends here: no done chunk, no exception

        client._run_attempt = fake_run_attempt
        events = await _collect(client.chat_stream([], None))
        return events, calls["n"]

    events, attempts = asyncio.run(scenario())
    assert attempts == 3, "truncated attempts must burn remaining retries"
    terminal = [c for c in events if c.done]
    assert terminal, f"no terminal chunk after truncated stream; events={events}"
    assert terminal[-1].finish_reason == "error"


# --------------------------------------------------------------------------
# F2: stop poisoning the next turn
# --------------------------------------------------------------------------


def test_cancelled_turn_does_not_poison_successor_turn():
    # user hits Stop mid-generation, then immediately sends a new message:
    # the successor turn must get a FRESH unset Event and stream normally
    client = _make_client(max_retries=1)

    async def scenario():
        ev_first = client.begin_inflight("sess-A")
        client.cancel_inflight("sess-A")  # Stop button
        ev_second = client.begin_inflight("sess-A")  # resend
        assert ev_second is not ev_first
        assert not ev_second.is_set()

        async def fake_run_attempt(**kwargs):
            yield StreamChunk(content="new turn works", done=True, finish_reason="stop")

        client._run_attempt = fake_run_attempt
        items = []
        async for item in client.stream_chat(
            [{"role": "user", "content": "hi"}], cancel_event=ev_second
        ):
            items.append(item)
        return items

    items = asyncio.run(scenario())
    assert items, "successor turn died instead of streaming"


def test_end_inflight_never_pops_a_newer_entry():
    # the cancelled turn's finally can run long after (stalled read, nested
    # tool call). By then a successor turn has begun and replaced the entry;
    # the late end_inflight must not retire the NEWER turn's bookkeeping.
    client = _make_client(max_retries=1)

    async def scenario():
        started = asyncio.Event()
        release_old_turn = asyncio.Event()
        holder: dict = {}
        results: dict = {}

        async def old_turn():
            holder["event"] = client.begin_inflight("sess-B")
            started.set()
            await release_old_turn.wait()  # stuck unwinding
            client.end_inflight("sess-B")  # its finally, far too late

        task = asyncio.create_task(old_turn())
        await started.wait()
        client.cancel_inflight("sess-B")
        new_event = client.begin_inflight("sess-B")  # successor begins
        results["fresh_unset"] = new_event is not holder["event"] and not new_event.is_set()
        release_old_turn.set()
        await task  # stale finally fires now
        results["newer_survives"] = (
            client.get_inflight_event("sess-B") is new_event
            and client.is_inflight("sess-B")
        )
        client.end_inflight("sess-B")  # successor completes normally
        results["clean_after_owner_ends"] = not client.is_inflight("sess-B")
        return results

    results = asyncio.run(scenario())
    assert results["fresh_unset"]
    assert results["newer_survives"], "late end_inflight popped the newer entry"
    assert results["clean_after_owner_ends"]


def test_sync_begin_end_pair_still_cleans_up():
    # callers outside any event loop (scripted health checks, tests): the
    # ownership token is unavailable, so begin/end must fall back to the
    # plain register/unregister behaviour
    client = _make_client(max_retries=1)
    event = client.begin_inflight("sess-C")
    assert isinstance(event, asyncio.Event)
    assert client.is_inflight("sess-C")
    assert client.get_inflight_event("sess-C") is event
    client.cancel_inflight("sess-C")
    assert not client.is_inflight("sess-C")  # marked inactive
    client.end_inflight("sess-C")
    assert not client.is_inflight("sess-C")
    assert client.get_inflight_event("sess-C") is None
    # cancelling an unknown session stays a harmless no-op
    client.cancel_inflight("sess-never-began")


def test_generation_cancelled_still_raised_on_live_cancel():
    # the fix must not neuter cancellation: a turn whose OWN event is set
    # (genuine Stop / disconnect) still aborts with GenerationCancelled
    client = _make_client(max_retries=1)

    async def scenario():
        ev = client.begin_inflight("sess-D")

        async def fake_run_attempt(**kwargs):
            yield StreamChunk(content="too slow", done=False)

        client._run_attempt = fake_run_attempt
        client.cancel_inflight("sess-D")
        try:
            await _collect(
                client.stream_chat(
                    [{"role": "user", "content": "hi"}], cancel_event=ev
                )
            )
        except GenerationCancelled:
            return True
        return False

    assert asyncio.run(scenario()), "live cancellation was swallowed"