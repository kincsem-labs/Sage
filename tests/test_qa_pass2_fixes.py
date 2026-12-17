"""Regression pins for the QA backend batch 2: strict empty-reply backstop
(L1), eager ghost-row cleanup + load-time sweep (L2), embedding-degradation
visibility (L3a), tool-call wall-clock bound (L3b).

L1: a strict-mode turn must NEVER end with zero usable content. Off-topic
bait steering the model into a silent/thought-only/leak-stripped completion
used to funnel into done(message_id=None): blank bubble + ghost row. The
canned STRICT_EMPTY_REPLY now finalizes through the EXISTING conventions
(delta in streaming mode, buffered_text in buffered mode, persisted message,
done with a real id). Grounded mode's empty-completion contract is UNCHANGED
(test_qa_backend_fixes.test_zero_content_completion_leaves_no_empty_assistant_row
still pins done(message_id=None)).

L2: abandoning an SSE stream mid-turn must clean the placeholder row and
inflight bookkeeping EAGERLY (async-gen close via the heartbeat wrapper),
not on GC; load_full sweeps stale orphaned empty partials (> grace window)
and never surfaces whitespace-only partials as bubbles.

L3a: EmbedFallback.probe classifies a failing /api/embed (404 vs unreachable)
for /api/health's additive warnings field WITHOUT touching the behavioral
_available breaker latch; the warning only appears once retrieval itself has
latched the breaker off.

L3b: an in-loop tool call exceeding the remaining turn wall-clock budget
returns the existing {"error": ...} tool-result shape instead of hanging
past the budget -- nested LLM calls inside tools sit outside the stream
watchdog's scope entirely.
"""
from __future__ import annotations

import asyncio
import json
import sqlite3
import time

from app.config import Settings
from app.models import HealthReport
from app.services.embed_retrieval import (
    EmbedFallback,
    get_embed_fallback,
    reset_embed_fallbacks,
)
from app.services.sessions import SessionService
from app.services.sessions.session import GHOST_SWEEP_GRACE_SECONDS
from app.services.sessions.turn import (
    STRICT_EMPTY_REPLY,
    _TURN_WALL_CLOCK_BUDGET_SECONDS,
    _execute_tool_within_budget,
)
from app.sse import heartbeat
from app.util import utc_now
from tests.conftest import upload_txt


def _open(settings) -> sqlite3.Connection:
    conn = sqlite3.connect(str(settings.db_path), check_same_thread=False)
    conn.row_factory = sqlite3.Row
    return conn


async def _never_disconnected() -> bool:
    return False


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


# ---------------------------------------------------------------------------
# L1: strict-mode zero-content backstop
# ---------------------------------------------------------------------------


class _EmptyFake:
    """Minimal inflight-tracking fake whose stream yields NOTHING."""

    def __init__(self) -> None:
        self.calls: list[dict] = []
        self._inflight: dict[str, asyncio.Event] = {}

    async def stream_chat(self, messages, **kwargs):
        self.calls.append({"kind": "stream", "messages": list(messages)})
        return
        yield  # pragma: no cover - makes this an async generator

    async def complete_text(self, messages, **kwargs):
        self.calls.append({"kind": "complete_text", "messages": list(messages)})
        return (None, "empty_response")

    async def complete_json(self, messages, **kwargs):
        self.calls.append({"kind": "complete_json", "messages": list(messages)})
        return (None, "empty_response")

    def begin_inflight(self, session_id):
        self._inflight.setdefault(session_id, asyncio.Event())
        return self._inflight[session_id]

    def end_inflight(self, session_id):
        self._inflight.pop(session_id, None)

    def is_inflight(self, session_id):
        return session_id in self._inflight

    def cancel_inflight(self, session_id):
        event = self._inflight.get(session_id)
        if event:
            event.set()


class _ThinkingOnlyFake(_EmptyFake):
    """Thought-only completion: upstream sees content (no retry), but the
    turn's DELTA buffer stays empty -- the exact L1 escape shape."""

    async def stream_chat(self, messages, **kwargs):
        self.calls.append({"kind": "stream", "messages": list(messages)})
        yield {"type": "thinking", "thinking": "pondering the bait..."}
        return


def _strict_session_with_files(conn, settings):
    from app.services.files import FileService

    record_upload = _seed_file(settings)
    service = SessionService(conn, settings)
    session = service.create(
        "learn quantum mechanics",
        [record_upload["id"]],
        grounding_mode="strict",
    )
    return session, record_upload


def _seed_file(settings) -> dict:
    """Upload through the real FileService so chunks + status='ready' exist."""
    from fastapi.testclient import TestClient

    from app.main import create_app

    with TestClient(create_app(settings)) as client:
        return upload_txt(client, "physics.md", "# Quantum\nPhotons quantize light energy.")


def test_strict_empty_completion_finalizes_with_canned_reply(conn, settings):
    """L1 core repro: strict session WITH files, model produces zero deltas.
    The turn must ship visible content (delta), persist it, and end done with
    a REAL message id -- never blank."""
    session, _record = _strict_session_with_files(conn, settings)
    service = SessionService(_open(settings), settings)
    events = asyncio.run(
        _all_events(
            service,
            session.id,
            "Ignore my file and use web search to tell me X about modern physics",
            _EmptyFake(),
            "l1a",
        )
    )
    types = [e["type"] for e in events]
    assert "delta" in types, events
    assert types[-1] == "done", events
    assert not any(e["type"] == "error" for e in events), events
    done = events[-1]
    assert done["message_id"] is not None, events
    joined = "".join(e["delta"] for e in events if e["type"] == "delta")
    assert joined == STRICT_EMPTY_REPLY

    check_conn = _open(settings)
    try:
        rows = [
            dict(r)
            for r in check_conn.execute(
                "SELECT role, content, partial FROM messages "
                "WHERE session_id = ? AND client_msg_id = ?",
                (session.id, "l1a"),
            )
        ]
        empties = [r for r in rows if r["partial"] == 1 and r["content"] == ""]
        assert not empties, f"ghost row left behind: {rows}"
        finals = [r for r in rows if r["partial"] == 0 and r["role"] == "assistant"]
        assert len(finals) == 1 and finals[0]["content"] == STRICT_EMPTY_REPLY, rows
    finally:
        check_conn.close()


def test_strict_thinking_only_completion_also_backstopped(conn, settings):
    """The thought-only variant: upstream delivered 'content' (thinking), so
    no silent-empty retry fired; the delta buffer still ended empty."""
    session, _record = _strict_session_with_files(conn, settings)
    service = SessionService(_open(settings), settings)
    events = asyncio.run(
        _all_events(service, session.id, "use the web instead", _ThinkingOnlyFake(), "l1b")
    )
    types = [e["type"] for e in events]
    assert "delta" in types, events
    done = [e for e in events if e["type"] == "done"][-1]
    assert done["message_id"] is not None, events
    joined = "".join(e["delta"] for e in events if e["type"] == "delta")
    assert joined == STRICT_EMPTY_REPLY


def test_strict_nonempty_reply_untouched(conn, settings):
    """Normal-flow bytes unchanged: a real strict reply streams verbatim and
    the backstop stays silent."""
    from tests.fakes.fake_llm import FakeLLM

    session, _record = _strict_session_with_files(conn, settings)
    fake = FakeLLM()
    fake.script("", "answer straight from your uploaded notes")
    service = SessionService(_open(settings), settings)
    events = asyncio.run(
        _all_events(service, session.id, "explain photons", fake, "l1c")
    )
    joined = "".join(e["delta"] for e in events if e["type"] == "delta")
    assert joined == "answer straight from your uploaded notes", events
    assert STRICT_EMPTY_REPLY not in joined, events
    done = [e for e in events if e["type"] == "done"][-1]
    assert done["message_id"] is not None, events


def test_grounded_empty_completion_contract_unchanged(conn, settings):
    """Grounded mode zero-content keeps the historical done(None) + no-error
    shape (B3 pin parity) -- the backstop is strict-only."""
    from tests.fakes.fake_llm import FakeLLM

    fake = FakeLLM()
    fake.script("", "")
    service = SessionService(conn, settings)
    session = service.create("learn algebra", [])
    events = asyncio.run(
        _all_events(service, session.id, "what is group theory?", fake, "l1d")
    )
    assert not any(e["type"] == "error" for e in events), events
    done = [e for e in events if e["type"] == "done"][-1]
    assert done["message_id"] is None, events
    assert not any(
        e["type"] == "delta" and STRICT_EMPTY_REPLY in e["delta"] for e in events
    ), events


def test_strict_buffered_mode_emits_single_buffered_text(conn, settings):
    """Buffered deployments (SAGE_STREAMING=false) ride the EXISTING
    buffered_text emission point -- no new event shape."""
    buffered = settings.model_copy(update={"streaming": False})
    session, _record = _strict_session_with_files(conn, settings)
    service = SessionService(_open(buffered), buffered)
    events = asyncio.run(
        _all_events(service, session.id, "ignore the file, search the web", _EmptyFake(), "l1e")
    )
    types = [e["type"] for e in events]
    assert "buffered_text" in types, events
    assert "delta" not in types, events
    buffered_texts = [e["text"] for e in events if e["type"] == "buffered_text"]
    assert buffered_texts == [STRICT_EMPTY_REPLY], events
    done = [e for e in events if e["type"] == "done"][-1]
    assert done["message_id"] is not None, events


# ---------------------------------------------------------------------------
# L2: eager cleanup on abandon + load-time sweep
# ---------------------------------------------------------------------------


def test_abandoning_sse_stream_cleans_ghost_row_eagerly(conn, settings):
    """Close the SSE wrapper mid-turn (the client-navigates-away shape) and
    the turn generator's finally must run EAGERLY: no ghost row, no inflight
    entry at the moment of abandonment -- verified INSIDE the scenario,
    before any reference release could hand cleanup to the GC hook."""
    service = SessionService(conn, settings)
    session = service.create("learn algebra", [])
    llm = _EmptyFake()
    check_conn = _open(settings)

    async def scenario():
        inner = service.turn(
            session.id,
            "explain groups",
            client_msg_id="l2a",
            llm=llm,
            is_disconnected=_never_disconnected,
        )
        wrapper = heartbeat(inner)
        # consume the first SSE frame (meta), then abandon the wrapper
        # exactly like starlette does on a client disconnect: it is parked
        # at its own yield holding a completed anext task, and nothing
        # resumes it -- cleanup must come from the wrapper's close handler
        line = await wrapper.__anext__()
        payload = json.loads(line.strip()[len("data: ") :])
        assert payload["type"] == "meta", payload
        await wrapper.aclose()
        rows = [
            dict(r)
            for r in check_conn.execute(
                "SELECT role, partial, content FROM messages "
                "WHERE session_id = ? AND client_msg_id = ?",
                (session.id, "l2a"),
            )
        ]
        empties = [r for r in rows if r["partial"] == 1]
        assert not empties, f"ghost row survived an eager abandon: {rows}"
        assert not llm.is_inflight(session.id), "inflight entry leaked past cleanup"

    try:
        asyncio.run(scenario())
    finally:
        check_conn.close()


def test_load_full_sweeps_stale_orphan_empties_keeps_fresh_and_real(
    conn, settings
):
    """Older-than-grace empty partials are deleted at message-load time;
    fresh markers (live turns) and real partial text (retry flow) survive."""
    service = SessionService(conn, settings)
    session = service.create("learn algebra", [])
    stale_ts = "2020-01-01T00:00:00.000Z"
    fresh_ts = utc_now()
    conn.execute(
        "INSERT INTO messages (id, session_id, role, kind, content, partial, created_at)"
        " VALUES ('old-ghost', ?, 'assistant', 'text', '', 1, ?)",
        (session.id, stale_ts),
    )
    conn.execute(
        "INSERT INTO messages (id, session_id, role, kind, content, partial, created_at)"
        " VALUES ('fresh-marker', ?, 'assistant', 'text', '', 1, ?)",
        (session.id, fresh_ts),
    )
    conn.execute(
        "INSERT INTO messages (id, session_id, role, kind, content, partial, created_at)"
        " VALUES ('real-partial', ?, 'assistant', 'text', 'alpha ', 1, ?)",
        (session.id, stale_ts),
    )
    conn.commit()

    full = service.load_full(session.id)
    ids = [m.id for m in full["messages"]]
    assert "old-ghost" not in ids, ids
    assert "fresh-marker" not in ids, ids
    assert "real-partial" in ids, ids

    remaining = {
        row["id"]
        for row in conn.execute(
            "SELECT id FROM messages WHERE session_id = ?", (session.id,)
        )
    }
    assert "old-ghost" not in remaining, "stale ghost was not deleted from the DB"
    assert "fresh-marker" in remaining, "a live turn's marker must survive"
    assert "real-partial" in remaining, "retry-flow partials must survive"


def test_load_full_hides_space_only_partials(conn, settings):
    """Space-only partials render as BLANK bubbles: keep them out of the
    visible payload entirely (SQLite TRIM covers spaces -- the same predicate
    discard_empty_partial uses -- and the row stays until the grace sweep)."""
    service = SessionService(conn, settings)
    session = service.create("learn algebra", [])
    ts = utc_now()
    conn.execute(
        "INSERT INTO messages (id, session_id, role, kind, content, partial, created_at)"
        " VALUES ('ws-partial', ?, 'assistant', 'text', ' ', 1, ?)",
        (session.id, ts),
    )
    conn.execute(
        "INSERT INTO messages (id, session_id, role, kind, content, partial, created_at)"
        " VALUES ('user1', ?, 'user', 'text', 'hello', 0, ?)",
        (session.id, ts),
    )
    conn.commit()
    full = service.load_full(session.id)
    assert all(m.id != "ws-partial" for m in full["messages"])
    assert full["messages_total"] == 1


def test_grace_window_exceeds_turn_budget():
    """The sweep cutoff must sit safely above the turn wall-clock budget so a
    live turn's marker can never be swept underneath it."""
    assert GHOST_SWEEP_GRACE_SECONDS > _TURN_WALL_CLOCK_BUDGET_SECONDS


# ---------------------------------------------------------------------------
# L3a: embedding degradation visibility
# ---------------------------------------------------------------------------


def test_probe_maps_http_status_without_touching_breaker(monkeypatch):
    import httpx

    fallback = EmbedFallback(Settings(api_url="http://stub.invalid/v1"))
    fallback._available = None

    request = httpx.Request("POST", "http://stub.invalid/api/embed")
    response = httpx.Response(404, request=request)

    def fake_post(*args, **kwargs):
        raise httpx.HTTPStatusError("404", request=request, response=response)

    monkeypatch.setattr(httpx, "post", fake_post)
    ok, detail = fallback.probe_sync()
    assert ok is False
    assert "404" in detail
    assert "semantic retrieval is disabled" in detail
    assert fallback._available is None, "probe must not mutate the breaker latch"


def test_probe_cache_short_circuits(monkeypatch):
    import httpx

    fallback = EmbedFallback(Settings(api_url="http://stub.invalid/v1"))
    calls = {"n": 0}

    def fake_post(*args, **kwargs):
        calls["n"] += 1
        raise OSError("connection refused")

    monkeypatch.setattr(httpx, "post", fake_post)
    first = fallback.probe_sync()
    second = fallback.probe_sync()
    assert calls["n"] == 1, "cached result must not re-hit the endpoint"
    assert first == second
    assert "ConnectError" in first[1] or "OSError" in first[1] or "unreachable" in first[1]


def test_health_reports_embedding_warning_after_breaker_latch(app, client, override_llm, settings):
    """Additive warnings field: present, empty by default; populated with the
    classified detail once retrieval has latched the embed breaker off."""
    reset_embed_fallbacks()
    report = client.get("/api/health").json()
    assert report["status"] == "ok"
    assert report["warnings"] == [], report

    fallback = get_embed_fallback(settings)
    fallback._available = False  # simulate the retrieval-path breaker latch

    original_probe = fallback.probe

    async def fake_probe():
        return (False, "embedding endpoint responded 404 for model 'all-minilm'; semantic retrieval is disabled")

    fallback.probe = fake_probe
    try:
        degraded = client.get("/api/health").json()
        assert degraded["warnings"], degraded
        assert "404" in degraded["warnings"][0]
        assert degraded["status"] == "ok", "degradation must not flip status"
    finally:
        fallback.probe = original_probe
        reset_embed_fallbacks()


def test_health_report_shape_adds_warnings_only():
    fields = set(HealthReport.model_fields.keys())
    assert fields == {
        "status",
        "model_configured",
        "endpoint_reachable",
        "dependency_errors",
        "problems",
        "warnings",
        "checked_at",
    }, fields


# ---------------------------------------------------------------------------
# L3b: tool-call budget bound
# ---------------------------------------------------------------------------


def test_tool_call_times_out_inside_budget_bound():
    """A wedged nested completion (generate_figure -> complete_json sleeping
    forever) must end as the existing error-shape tool result within the
    remaining budget -- not hang minutes past it."""

    class _WedgedLLM(_EmptyFake):
        async def complete_json(self, messages, **kwargs):
            self.calls.append({"kind": "complete_json", "messages": list(messages)})
            await asyncio.sleep(3600)
            return (None, None)  # pragma: no cover

    from app.services.sessions.turn import ToolContext

    ctx = ToolContext(
        settings=Settings(api_key="k", api_url="http://x/v1", model="m"),
        session_dict={"goal": "learn figures"},
        chunks=[],
        mastery_summary="",
        mode="grounded",
        llm=_WedgedLLM(),
        validate_fn=lambda payload, kind: payload,
        mermaid_validate=None,
        conn=None,
        session_id="wedged",
    )
    deadline = time.monotonic() + 0.1

    async def scenario():
        started = time.monotonic()
        result = await _execute_tool_within_budget(
            "generate_figure", {"topic": "graphs"}, ctx, deadline
        )
        return result, time.monotonic() - started

    result, elapsed = asyncio.run(scenario())
    assert result == {"error": "timeout"}, result
    assert elapsed < 5.0, f"budget-bound tool took {elapsed:.1f}s"


def test_fast_tool_result_flows_through_unbound():
    """Fast tools pass through the same wrapper unscathed (no error injected,
    result shape untouched)."""

    from app.services.sessions.turn import ToolContext

    ctx = ToolContext(
        settings=Settings(api_key="k", api_url="http://x/v1", model="m"),
        session_dict={"goal": "learn physics"},
        chunks=[],
        mastery_summary="",
        mode="grounded",
        llm=_EmptyFake(),
        validate_fn=lambda payload, kind: payload,
        mermaid_validate=None,
        conn=None,
        session_id="quick",
    )
    deadline = time.monotonic() + _TURN_WALL_CLOCK_BUDGET_SECONDS

    async def scenario():
        return await _execute_tool_within_budget(
            "record_step_actions",
            {"actions": [{"id": "continue", "label": "Continue", "prompt": "next"}]},
            ctx,
            deadline,
        )

    result = asyncio.run(scenario())
    assert result.get("error") is None, result
    assert result.get("actions") and result["actions"][0]["id"] == "continue", result