"""Characterization snapshot of the bounded conversation-arc rendering (R-03).

Complements tests/test_conversation_arc.py (which pins PERF-03's bounded FETCH):
these tests freeze the EXACT rendered digest at and above CONVERSATION_ARC_MAX_MESSAGES
so any refactor of turn.py's arc construction (R-05) must reproduce these bytes:

- the exact window boundary: seeding precisely LIMIT messages means the live
  turn pushes one row past the bound and exactly ONE older message is omitted
- the '(K earlier messages omitted)' prefix line: position (first), exact K
- per-line rendering: 'Learner:'/'You:' labels, newline flattening to spaces,
  160-char snippet truncation with the '…' ellipsis suffix, inner whitespace kept
- chronological ordering after the DESC-LIMIT + reverse fetch, including the
  rowid tiebreaker when every row shares one timestamp
- blank/whitespace-only rows never qualify for the window or the omission count
"""

from __future__ import annotations

import asyncio
import sqlite3
from datetime import datetime, timedelta, timezone

import pytest

from app.db import init_db
from app.services.sessions import SessionService
from app.services.sessions import turn as turn_module
from app.util import new_id
from tests.fakes.fake_llm import FakeLLM

LIMIT = turn_module.CONVERSATION_ARC_MAX_MESSAGES


def _ts(offset_seconds: int) -> str:
    base = datetime(2026, 1, 1, tzinfo=timezone.utc)
    return (base + timedelta(seconds=offset_seconds)).isoformat(
        timespec="milliseconds"
    ).replace("+00:00", "Z")


def _open(settings) -> sqlite3.Connection:
    init_db(settings.db_path)
    conn = sqlite3.connect(str(settings.db_path), check_same_thread=False)
    conn.row_factory = sqlite3.Row
    return conn


def _seed(conn, session_id, contents, *, shared_timestamp: bool = False):
    """Alternate user/assistant rows; strictly increasing ts unless shared."""
    for i, content in enumerate(contents):
        role = "user" if i % 2 == 0 else "assistant"
        stamp = _ts(0) if shared_timestamp else _ts(i)
        conn.execute(
            "INSERT INTO messages (id, session_id, client_msg_id, role, kind,"
            " content, payload_json, citations_json, partial, created_at)"
            " VALUES (?, ?, NULL, ?, 'text', ?, NULL, '[]', 0, ?)",
            (new_id(), session_id, role, content, stamp),
        )
    conn.commit()


@pytest.fixture
def captured_states(monkeypatch):
    captured: list[dict] = []
    real = turn_module.build_chat_messages

    def spy(session, user_text, chunks, mastery_summary, mode, *args, **kwargs):
        state = kwargs.get("lesson_state")
        if state is not None:
            captured.append(dict(state))
        return real(session, user_text, chunks, mastery_summary, mode, *args, **kwargs)

    monkeypatch.setattr(turn_module, "build_chat_messages", spy)
    return captured


def _make_session(settings) -> str:
    conn = _open(settings)
    session = SessionService(conn, settings).create("learn arcs", [])
    session_id = session.id
    conn.close()
    return session_id


def _run_turn(settings, session_id: str, user_text: str) -> list[dict]:
    service = SessionService(_open(settings), settings)
    llm = FakeLLM()

    async def _never() -> bool:
        return False

    async def _collect(gen):
        return [e async for e in gen]

    return asyncio.run(
        _collect(
            service.turn(
                session_id,
                user_text,
                client_msg_id=new_id(),
                llm=llm,
                is_disconnected=_never,
            )
        )
    )


def _arc(settings, captured) -> str:
    assert captured, "no turn captured"
    return captured[-1].get("conversation_arc") or ""


def test_window_boundary_exactly_one_omission_when_seeded_equals_cap(settings, captured_states):
    # Seeding exactly LIMIT qualifying messages + the live user row persisted
    # this turn = LIMIT+1 total: the SQL window keeps the newest LIMIT, so
    # EXACTLY the oldest seeded message is omitted (K=1) and the live message
    # renders last.
    seeded = [f"seeded message {i}" for i in range(LIMIT)]
    session_id = _make_session(settings)
    conn = _open(settings)
    _seed(conn, session_id, seeded)
    conn.close()

    _run_turn(settings, session_id, "live question")
    arc = _arc(settings, captured_states)
    lines = [ln for ln in arc.split("\n") if ln.strip()]

    assert lines[0] == "(1 earlier messages omitted)"
    body = lines[1:]
    assert len(body) == LIMIT  # LIMIT-1 seeded snippets + the live message
    # seeded index 1 is an assistant row (odd index) -> 'You:'
    assert body[0] == f"You: {seeded[1]}"
    assert body[-1] == "Learner: live question"
    # the oldest seeded row is gone, everything from index 1 on is present
    assert seeded[0] not in arc
    assert seeded[LIMIT - 1] in arc


def test_exact_line_rendering_labels_flattening_and_truncation(settings, captured_states):
    long_text = "x" * 200
    exactly_160 = "y" * 160
    seeded = [
        "hello there",
        "multi\nline\tmessage",
        long_text,
        exactly_160,
        "trailing   spaces   kept?",
    ]
    session_id = _make_session(settings)
    conn = _open(settings)
    _seed(conn, session_id, seeded)
    conn.close()

    _run_turn(settings, session_id, "wrap up")
    arc = _arc(settings, captured_states)
    lines = arc.split("\n")

    # seeded roles alternate starting with user (index 0 = Learner)
    assert lines == [
        "Learner: hello there",
        "You: multi line\tmessage",
        f"Learner: {'x' * 160}…",
        "You: " + exactly_160,
        "Learner: trailing   spaces   kept?",
        "Learner: wrap up",
    ]
    # exactly-160 is NOT truncated (the guard is len > 160); 200 loses 40 chars
    assert "…" not in lines[3]
    assert lines[2].endswith("…")  # ellipsis is the very last character


def test_shared_timestamp_rows_order_by_rowid_insertion(settings, captured_states):
    # Every seeded row shares one created_at: the rowid DESC tiebreaker must
    # still yield strict insertion order after reversal. Seed one PAST the cap
    # so the omission line also exercises the tie path.
    seeded = [f"tied message {i}" for i in range(LIMIT + 3)]
    session_id = _make_session(settings)
    conn = _open(settings)
    _seed(conn, session_id, seeded, shared_timestamp=True)
    conn.close()

    _run_turn(settings, session_id, "tie breaker check")
    arc = _arc(settings, captured_states)
    lines = [ln for ln in arc.split("\n") if ln.strip()]

    # total qualifying = LIMIT + 3 seeded + 1 live; window keeps newest LIMIT
    assert lines[0] == "(4 earlier messages omitted)"
    body = lines[1:]
    indices = []
    for ln in body:
        marker = ln.split("tied message ", 1)
        if len(marker) == 2:
            indices.append(int(marker[1].split()[0]))
    assert indices == sorted(indices)
    assert indices == list(range(4, LIMIT + 3))
    assert body[-1] == "Learner: tie breaker check"


def test_blank_and_whitespace_only_rows_never_qualify(settings, captured_states):
    """FIXED (was a KNOWN QUIRK pinned verbatim in R-03): whitespace-only
    content no longer sneaks into the digest.

    The qualifying predicate used to be TRIM(COALESCE(content,'')) != '',
    and SQLite's bare TRIM strips ONLY spaces: a row of tabs/newlines passed
    the filter and rendered a near-empty arc line ('Learner: \\t '). The
    predicate now hands TRIM an explicit whitespace charset, so
    whitespace-only rows are excluded from the window AND from the omission
    count, exactly like empty and space-only rows.
    """
    session_id = _make_session(settings)
    conn = _open(settings)
    contents = ["real one", "", "   ", "real two", "\t\n"]
    for i, content in enumerate(contents):
        role = "user" if i % 2 == 0 else "assistant"
        conn.execute(
            "INSERT INTO messages (id, session_id, client_msg_id, role, kind,"
            " content, payload_json, citations_json, partial, created_at)"
            " VALUES (?, ?, NULL, ?, 'text', ?, NULL, '[]', 0, ?)",
            (new_id(), session_id, role, content, _ts(i)),
        )
    conn.commit()
    conn.close()

    _run_turn(settings, session_id, "still short")
    arc = _arc(settings, captured_states)
    assert "omitted" not in arc
    # index 4 ("\t\n") is whitespace-only: excluded, not rendered
    assert arc == "\n".join(
        [
            "Learner: real one",
            "You: real two",
            "Learner: still short",
        ]
    )


def test_whitespace_only_assistant_reply_not_used_as_previous_reply(
    settings, captured_states
):
    # direct unit pin for the same predicate on the your_previous_reply
    # selector: a whitespace-only assistant row must not shadow the real
    # previous reply (it used to win the LIMIT 1 pick and inject junk)
    session_id = _make_session(settings)
    conn = _open(settings)
    seeded = [
        ("user", "first question"),
        ("assistant", "the quadratic formula"),
        ("user", "thanks"),
        ("assistant", "\t\n"),
    ]
    for i, (role, content) in enumerate(seeded):
        conn.execute(
            "INSERT INTO messages (id, session_id, client_msg_id, role, kind,"
            " content, payload_json, citations_json, partial, created_at)"
            " VALUES (?, ?, NULL, ?, 'text', ?, NULL, '[]', 0, ?)",
            (new_id(), session_id, role, content, _ts(i)),
        )
    conn.commit()
    conn.close()

    _run_turn(settings, session_id, "wrap up")
    state = captured_states[-1]
    assert state["your_previous_reply"].startswith("the quadratic formula")


def test_partial_rows_are_invisible_to_the_arc(settings, captured_states):
    # partial=1 rows (in-flight markers, cancelled turns) never appear in the
    # digest regardless of content, and do not inflate the omission count.
    session_id = _make_session(settings)
    conn = _open(settings)
    for i, (role, content, partial) in enumerate(
        [
            ("user", "asked something", 0),
            ("assistant", "half-written thought", 1),
            ("assistant", "finished reply", 0),
        ]
    ):
        conn.execute(
            "INSERT INTO messages (id, session_id, client_msg_id, role, kind,"
            " content, payload_json, citations_json, partial, created_at)"
            " VALUES (?, ?, NULL, ?, 'text', ?, NULL, '[]', ?, ?)",
            (new_id(), session_id, role, content, partial, _ts(i)),
        )
    conn.commit()
    conn.close()

    _run_turn(settings, session_id, "next")
    arc = _arc(settings, captured_states)
    assert "half-written thought" not in arc
    assert "omitted" not in arc
    lines = [ln for ln in arc.split("\n") if ln.strip()]
    assert lines == [
        "Learner: asked something",
        "You: finished reply",
        "Learner: next",
    ]