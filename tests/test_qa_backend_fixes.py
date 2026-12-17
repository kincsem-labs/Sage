"""Regression pins for the QA backend batch: B3 ghost rows, B4 aclose race,
B2 stream idle watchdog.

B3: an interrupted or zero-content turn must not leave its placeholder
assistant row (role='assistant', content='', partial=1) behind forever.
Rows holding real partial text stay (retry flow depends on them); the
hidden-continue intercept residue stays pinned by
test_turn_hidden_continue.py and is exempt from cleanup here.

B4: cancelling an in-flight anext read and immediately closing the same
async generator surfaces CPython's 'aclose(): asynchronous generator is
already running' RuntimeError; _aclose_stream downgrades exactly that
condition and keeps warning for anything else.

B2: settings.stream_idle_timeout bounds item arrival at the turn level.
A stall raises StreamIdleError through the existing SSE error-event path
(no new wire shape); normal flow passes items through byte-identically.
"""
from __future__ import annotations

import asyncio
import logging
import sqlite3

from app.config import Settings
from app.errors import GenerationCancelled, ProviderError, StreamIdleError
from app.llm.client.core import SageOllamaClient, _aclose_stream
from app.services.sessions import SessionService
from app.services.sessions.turn import (
    _STREAM_IDLE_MESSAGE,
    _iter_stream_items,
)
from tests.fakes.fake_llm import FakeLLM


def _open(settings) -> sqlite3.Connection:
    conn = sqlite3.connect(str(settings.db_path), check_same_thread=False)
    conn.row_factory = sqlite3.Row
    return conn


async def _never_disconnected() -> bool:
    return False


class _StallingStream:
    """Anext never resolves (the live provider stall); counts cancellations."""

    def __init__(self) -> None:
        self.cancelled_reads = 0

    def __aiter__(self):
        return self

    async def __anext__(self):
        try:
            await asyncio.sleep(3600)
        except asyncio.CancelledError:
            self.cancelled_reads += 1
            raise
        raise StopAsyncIteration


class _RacingAcquireStream:
    """aclose() that reproduces CPython's already-running-generator race."""

    def __init__(self) -> None:
        self.aclose_calls = 0

    def __aiter__(self):
        return self.items()

    async def items(self):
        await asyncio.sleep(3600)
        yield "never"

    async def aclose(self) -> None:
        self.aclose_calls += 1
        raise RuntimeError(
            "aclose(): asynchronous generator is already running"
        )


# ---------------------------------------------------------------------------
# B3: ghost empty assistant rows
# ---------------------------------------------------------------------------


def _assistant_rows(conn, session_id, client_msg_id):
    return [
        dict(row)
        for row in conn.execute(
            "SELECT role, content, partial FROM messages "
            "WHERE session_id = ? AND client_msg_id = ?",
            (session_id, client_msg_id),
        )
    ]


async def _all_events(service, session_id, text, llm, client_msg_id):
    return [
        event
        async for event in service.turn(
            session_id,
            text,
            client_msg_id=client_msg_id,
            llm=llm,
            is_disconnected=_never_disconnected,
        )
    ]


def test_stop_before_content_leaves_no_empty_assistant_row(conn, settings):
    """Live-B3 repro shape: Stop lands before the first delta arrives, so
    the cancel event is ALREADY set when the turn starts consuming a
    stalled provider stream. The turn's watchdog wake must abort cleanly
    (no hang waiting on the stream) and the placeholder assistant row must
    be gone when the cancelled turn unwinds."""
    session = SessionService(conn, settings).create("learn algebra", [])

    class _StalledFake(FakeLLM):
        async def stream_chat(self, messages, **kwargs):
            self.calls.append({"kind": "stream", "messages": messages})
            while True:
                await asyncio.sleep(3600)
                # unreachable; the yield only exists to make this an
                # async generator rather than a bare coroutine
                yield {"type": "delta", "delta": ""}

    stalled = _StalledFake()
    stalled.begin_inflight(session.id).set()
    service = SessionService(_open(settings), settings)
    events = asyncio.run(
        _all_events(service, session.id, "explain groups", stalled, "ghost1")
    )
    errors = [e for e in events if e.get("type") == "error"]
    assert len(errors) == 1, events
    assert errors[0]["code"] == "cancelled", errors

    check_conn = _open(settings)
    try:
        rows = _assistant_rows(check_conn, session.id, "ghost1")
        empties = [r for r in rows if r["partial"] == 1 and r["content"] == ""]
        assert not empties, f"ghost empty assistant row left behind: {rows}"
    finally:
        check_conn.close()


def test_zero_content_completion_leaves_no_empty_assistant_row(conn, settings):
    """Model replies with no deltas at all: turn ends done(message_id=None)
    and must not strand the placeholder row."""
    session = SessionService(conn, settings).create("learn algebra", [])
    fake_llm = FakeLLM()
    # empty substring matches any history; scripted reply is empty -> the
    # fake streams zero deltas (the silent-completion case)
    fake_llm.script("", "")
    service = SessionService(_open(settings), settings)
    events = asyncio.run(
        _all_events(service, session.id, "what is group theory?", fake_llm, "ghost2")
    )
    assert not any(e.get("type") == "error" for e in events), events
    done = [e for e in events if e.get("type") == "done"]
    assert done and done[-1]["message_id"] is None, events

    check_conn = _open(settings)
    try:
        rows = _assistant_rows(check_conn, session.id, "ghost2")
        assert not [
            r for r in rows if r["partial"] == 1 and r["content"] == ""
        ], f"empty completion left a ghost row: {rows}"
    finally:
        check_conn.close()


def test_real_partial_text_survives_for_retry_flow(conn, settings):
    """Mid-stream failure keeps the partial row; retry semantics rely on it
    (pinned by test_mid_stream_failure_persists_partial / test_retry_*)."""

    class _MidFailFake(FakeLLM):
        async def stream_chat(self, messages, **kwargs):
            self.calls.append({"kind": "stream", "messages": messages})
            yield {"type": "delta", "delta": "alpha "}
            raise ProviderError("upstream", "mid-stream boom")

    session = SessionService(conn, settings).create("learn algebra", [])
    service = SessionService(_open(settings), settings)
    asyncio.run(_all_events(service, session.id, "go", _MidFailFake(), "keep1"))
    check_conn = _open(settings)
    try:
        rows = _assistant_rows(check_conn, session.id, "keep1")
        partials = [r for r in rows if r["partial"] == 1]
        assert len(partials) == 1, rows
        assert partials[0]["content"] == "alpha ", rows
    finally:
        check_conn.close()


def test_discard_empty_partial_is_scoped_and_immune_to_finalized_rows(
    conn, settings
):
    service = SessionService(conn, settings)
    session = service.create("learn algebra", [])
    service.save_partial_marker(session.id, "d1")
    service.persist_partial_content(session.id, "d1", "real text")
    service.save_partial_marker(session.id, "d2")
    other = service.create("other session", [])
    service.save_partial_marker(other.id, "d3")

    assert service.discard_empty_partial(session.id, "d1") is False
    assert service.discard_empty_partial(session.id, "d2") is True
    assert service.discard_empty_partial(session.id, "d2") is False
    assert conn.execute(
        "SELECT COUNT(*) AS n FROM messages WHERE session_id = ? "
        "AND client_msg_id = 'd1'",
        (session.id,),
    ).fetchone()["n"] == 1
    other_check = _open(settings)
    try:
        assert other_check.execute(
            "SELECT COUNT(*) AS n FROM messages WHERE client_msg_id = 'd3'"
        ).fetchone()["n"] == 1
    finally:
        other_check.close()


# ---------------------------------------------------------------------------
# B4: aclose race guard
# ---------------------------------------------------------------------------


def test_aclose_stream_downgrades_only_the_race_error(caplog):
    async def scenario():
        with caplog.at_level(logging.WARNING, logger="app"):
            await _aclose_stream(_RacingAcquireStream())
        return list(caplog.records)

    records = asyncio.run(scenario())
    warnings = [r for r in records if r.levelno >= logging.WARNING]
    assert not warnings, (
        "race error must not warn: " + repr([r.getMessage() for r in warnings])
    )


def test_aclose_stream_still_warns_on_other_close_failures(caplog):
    class _BrokenStream:
        async def aclose(self):
            raise OSError("socket gone during shutdown")

    async def scenario():
        with caplog.at_level(logging.DEBUG, logger="app"):
            await _aclose_stream(_BrokenStream())
        return list(caplog.records)

    records = asyncio.run(scenario())
    warns = [r for r in records if r.levelno >= logging.WARNING]
    assert len(warns) == 1, [r.getMessage() for r in records]
    assert "OSError" in warns[0].getMessage()


def test_aclose_stream_tolerates_streams_without_aclose(caplog):
    class _NoAclose:
        pass

    async def scenario():
        await _aclose_stream(_NoAclose())
        return True

    assert asyncio.run(scenario()) is True


def test_live_race_via_hybrid_watchdog_produces_no_warning(caplog):
    """End-to-end guard: hang a hybrid stream, fire the stall watchdog, and
    the stop-path close sequence logs no WARNING (the live B4 repro shape)."""
    from app.llm.client.config import OllamaClientConfig

    client = SageOllamaClient(
        OllamaClientConfig(
            host="http://stub.invalid",
            model="stub",
            streaming=True,
            max_retries=1,
            request_timeout=0.05,
        )
    )
    gen = _RacingAcquireStream()

    class _StubChatClient:
        async def chat(self, **kwargs):
            return gen

    async def fake_next():
        return _StubChatClient(), "stub"

    client._next_client = fake_next

    async def scenario():
        with caplog.at_level(logging.WARNING, logger="app"):
            try:
                async for _chunk in client._hybrid_chat(
                    {"model": "stub", "messages": []}
                ):
                    pass
            except ProviderError:
                pass
            for _ in range(5):
                await asyncio.sleep(0)
        return [
            r
            for r in caplog.records
            if r.levelno >= logging.WARNING
            and "already running" in r.getMessage()
        ]

    race_warnings = asyncio.run(scenario())
    assert not race_warnings, race_warnings
    assert gen.aclose_calls == 1, "close must still be attempted exactly once"


# ---------------------------------------------------------------------------
# B2: app-side stream idle watchdog
# ---------------------------------------------------------------------------


def test_stream_idle_timeout_setting_defaults():
    default_settings = Settings(
        api_key="k", api_url="http://x/v1", model="m", _env_file=None
    )
    assert default_settings.stream_idle_timeout == 120.0
    disabled = Settings(
        api_key="k",
        api_url="http://x/v1",
        model="m",
        stream_idle_timeout=0,
        _env_file=None,
    )
    assert disabled.stream_idle_timeout == 0


def test_watchdog_passes_items_through_byte_identically():
    async def good_stream():
        for piece in ("hello ", "world"):
            await asyncio.sleep(0)
            yield piece

    async def scenario():
        return [item async for item in _iter_stream_items(good_stream(), 30.0)]

    assert asyncio.run(scenario()) == ["hello ", "world"]


def test_watchdog_disabled_when_zero():
    async def two_item_stream():
        yield "a"
        await asyncio.sleep(0)
        yield "b"

    async def scenario():
        collected = []
        async for item in _iter_stream_items(two_item_stream(), 0):
            collected.append(item)
        return collected

    assert asyncio.run(scenario()) == ["a", "b"]


def test_watchdog_raises_stream_idle_on_stall():
    stream = _StallingStream()

    async def scenario():
        loop = asyncio.get_running_loop()
        started = loop.time()
        try:
            async for _item in _iter_stream_items(stream, 0.05):
                pass
        except StreamIdleError as exc:
            return exc, stream, loop.time() - started
        raise AssertionError("stall was not detected")

    exc, stream, elapsed = asyncio.run(scenario())
    assert exc.message == _STREAM_IDLE_MESSAGE
    assert exc.code == "timeout"
    assert exc.retryable is False
    assert exc.detail is None
    assert (
        stream.cancelled_reads >= 1
    ), "pending read must be cancelled into the generator"
    assert elapsed < 5.0


def test_watchdog_cancel_event_ends_a_stalled_stream_immediately():
    stream = _StallingStream()
    cancel = asyncio.Event()

    async def scenario():
        loop = asyncio.get_running_loop()
        started = loop.time()

        async def press_stop():
            await asyncio.sleep(0.05)
            cancel.set()

        asyncio.ensure_future(press_stop())
        try:
            async for _item in _iter_stream_items(stream, 0, cancel):
                pass
        except GenerationCancelled as exc:
            return exc, loop.time() - started
        raise AssertionError("cancel event did not end the stalled stream")

    exc, elapsed = asyncio.run(scenario())
    assert exc.code == "cancelled"
    assert elapsed < 2.0, f"stop wake should be immediate, took {elapsed:.2f}s"


def test_watchdog_exception_from_upstream_propagates_unchanged():
    async def broken_stream():
        yield "ok "
        raise ValueError("boom")

    async def scenario():
        collected = []
        try:
            async for item in _iter_stream_items(broken_stream(), 30.0):
                collected.append(item)
        except ValueError as exc:
            return collected, str(exc)
        raise AssertionError("upstream error swallowed")

    collected, message = asyncio.run(scenario())
    assert collected == ["ok "]
    assert message == "boom"


def test_turn_watchdog_fires_end_to_end_with_stalling_client(conn, settings):
    """Full turn() against a client whose stream never produces an item."""
    stalled_settings = settings.model_copy(update={"stream_idle_timeout": 0.05})

    class _DeadlockLLM(FakeLLM):
        async def stream_chat(self, messages, **kwargs):
            self.calls.append({"kind": "stream", "messages": messages})
            while True:
                await asyncio.sleep(3600)
                # unreachable; the yield only exists to make this an
                # async generator rather than a bare coroutine
                yield {"type": "delta", "delta": ""}

    session = SessionService(conn, settings).create("learn algebra", [])
    service = SessionService(_open(stalled_settings), stalled_settings)

    async def scenario():
        return await _all_events(
            service, session.id, "why stall?", _DeadlockLLM(), "idle1"
        )

    events = asyncio.run(scenario())
    errors = [e for e in events if e.get("type") == "error"]
    assert len(errors) == 1, events
    err = errors[0]
    assert err["code"] == "timeout"
    assert err["message"] == _STREAM_IDLE_MESSAGE
    assert err["detail"] is None
    assert err["retryable"] is False
    assert not [e for e in events if e.get("type") == "done"], events