"""PERF-03 regression tests: the conversation-arc digest must be bounded.

Before the fix, every turn SELECTed ALL non-partial messages of the session
(no LIMIT) to build the 'conversation_arc' prompt digest, so prompt size grew
linearly with session length (quadratic cumulative cost, eventual context
overflow). The fix bounds the fetch at the SQL layer to the most recent
CONVERSATION_ARC_MAX_MESSAGES complete messages plus one COUNT of the excluded
older rows, rendered as an omission-prefix line.

Safety property pinned by test_short_session: sessions shorter than the cap
must render a BYTE-IDENTICAL arc to the pre-fix behavior.
"""

from __future__ import annotations

import asyncio
import sqlite3
from datetime import datetime, timedelta, timezone

import pytest

from app.db import init_db
from app.services.sessions.session import SessionService
from app.services.sessions import turn as turn_module
from app.util import new_id
from tests.fakes.fake_llm import FakeLLM


def _ts(offset_seconds: int) -> str:
    """Deterministic UTC timestamp, distinct per message index."""
    base = datetime(2026, 1, 1, tzinfo=timezone.utc)
    return (base + timedelta(seconds=offset_seconds)).isoformat(
        timespec="milliseconds"
    ).replace("+00:00", "Z")


def _open(settings):
    init_db(settings.db_path)
    conn = sqlite3.connect(str(settings.db_path), check_same_thread=False)
    conn.row_factory = sqlite3.Row
    return conn


def _seed_messages(conn: sqlite3.Connection, session_id: str, contents: list[str]) -> None:
    """Insert one completed user/assistant alternating exchange per content.

    Timestamps are strictly increasing (1s apart) so ordering is unambiguous;
    real-world inserts can share a millisecond, hence the rowid tiebreaker in
    the bounded fetch matches production's effective insertion order.
    """
    for i, content in enumerate(contents):
        role = "user" if i % 2 == 0 else "assistant"
        conn.execute(
            "INSERT INTO messages (id, session_id, client_msg_id, role, kind,"
            " content, payload_json, citations_json, partial, created_at)"
            " VALUES (?, ?, NULL, ?, 'text', ?, NULL, '[]', 0, ?)",
            (new_id(), session_id, role, content, _ts(i)),
        )
    conn.commit()


async def _collect(generator):
    return [event async for event in generator]


async def _never_disconnected() -> bool:
    return False


@pytest.fixture
def captured_states(monkeypatch):
    """Spy on build_chat_messages to capture the lesson_state dict per call."""
    captured: list[dict] = []
    real = turn_module.build_chat_messages

    def spy(session, user_text, chunks, mastery_summary, mode, *args, **kwargs):
        state = kwargs.get("lesson_state")
        if state is not None:
            captured.append(dict(state))
        return real(session, user_text, chunks, mastery_summary, mode, *args, **kwargs)

    monkeypatch.setattr(turn_module, "build_chat_messages", spy)
    return captured


def _run_turn(settings, session_id: str, user_text: str) -> list[dict]:
    """Drive one full server turn against a temp DB; returns SSE events."""
    conn = _open(settings)
    service = SessionService(conn, settings)
    llm = FakeLLM()
    return asyncio.run(
        _collect(
            service.turn(
                session_id,
                user_text,
                client_msg_id=new_id(),
                llm=llm,
                is_disconnected=_never_disconnected,
            )
        )
    )


def _make_session(settings) -> str:
    conn = _open(settings)
    session = SessionService(conn, settings).create("learn group theory", [])
    session_id = session.id
    conn.close()
    return session_id


def _arc_lines(arc: str) -> list[str]:
    return [line for line in arc.split("\n") if line.strip()]


LIMIT = getattr(turn_module, "CONVERSATION_ARC_MAX_MESSAGES", None)


def test_module_constant_exists():
    assert isinstance(LIMIT, int) and LIMIT > 0, (
        "turn.py must define CONVERSATION_ARC_MAX_MESSAGES (the named bound);"
        " without it the arc fetch is unbounded (PERF-03)"
    )


def test_long_session_arc_is_bounded_with_omission_line(settings, captured_states):
    """400 seeded messages + the live turn message -> arc <= N snippets plus
    exactly one '(K earlier messages omitted)' prefix line with the exact K."""
    n_seeded = 400
    session_id = _make_session(settings)
    conn = _open(settings)
    _seed_messages(conn, session_id, [f"message number {i}" for i in range(n_seeded)])
    conn.close()

    events = _run_turn(settings, session_id, "where were we?")
    assert any(e.get("type") == "done" for e in events), events

    arc = captured_states[-1].get("conversation_arc") or ""
    lines = _arc_lines(arc)
    omission_lines = [ln for ln in lines if ln.endswith("earlier messages omitted)")]
    snippet_lines = [ln for ln in lines if ln not in omission_lines]

    # (a) bounded: at most N snippets, exactly one omission line
    assert len(snippet_lines) <= LIMIT, (
        f"arc has {len(snippet_lines)} snippets, cap is {LIMIT} (PERF-03 regression)"
    )
    assert len(omission_lines) == 1, f"expected exactly one omission line, got {lines[:2]}"

    # the omission count must be the exact remainder: total qualifying rows
    # (400 seeded + 1 live user message persisted this turn) minus what is shown
    expected_omitted = (n_seeded + 1) - len(snippet_lines)
    assert omission_lines[0] == f"({expected_omitted} earlier messages omitted)"

    # newest content present, oldest content gone
    assert "message number 399" in arc
    assert "message number 0" not in arc
    assert lines[-1] == "Learner: where were we?"


def test_long_session_ordering_is_newest_first_after_reversal(settings, captured_states):
    """The DESC-LIMIT-then-reverse fetch must preserve chronological order:
    the omission line leads, then ascending message indices, live message last."""
    n_seeded = 400
    session_id = _make_session(settings)
    conn = _open(settings)
    _seed_messages(conn, session_id, [f"message number {i}" for i in range(n_seeded)])
    conn.close()

    _run_turn(settings, session_id, "wrap up please")
    arc = captured_states[-1].get("conversation_arc") or ""
    lines = _arc_lines(arc)

    body = [ln for ln in lines if not ln.endswith("earlier messages omitted)")]
    assert body[0] != "Learner: wrap up please", "live message must be LAST, not first"
    indices = []
    for ln in body:
        marker = ln.split("message number ", 1)
        assert len(marker) == 2 or ln == "Learner: wrap up please"
        if len(marker) == 2:
            indices.append(int(marker[1].split()[0]))
    assert indices == sorted(indices), "snippet order is not chronological after reversal"
    assert indices and indices[-1] == n_seeded - 1, "newest seeded message missing"


def test_short_session_arc_byte_identical_to_pre_fix_behavior(settings, captured_states):
    """Sessions shorter than the cap: arc must equal the hand-built pre-fix
    string exactly (same lines, same order, no omission prefix)."""
    seeded = [
        "hello there",
        "hi! what would you like to learn?",
        "group theory basics\nwith a newline",  # newline -> flattened to space
        "x" * 200,  # over the 160-char snippet trim
        "short tail question?",
    ]
    session_id = _make_session(settings)
    conn = _open(settings)
    _seed_messages(conn, session_id, seeded)
    conn.close()

    live_text = "and one more thing"
    _run_turn(settings, session_id, live_text)
    arc = captured_states[-1].get("conversation_arc") or ""

    # expected string constructed manually from the PRE-FIX algorithm:
    # all rows chronological (seeded interleaved roles + the live user row
    # persisted before the arc build), newline-flattened, 160-char snippets,
    # Learner/You labels, joined with newlines, NO omission prefix.
    def snippet(text: str) -> str:
        flat = text.replace("\n", " ")
        return flat[:160] + ("…" if len(flat) > 160 else "")

    # rebuild the true chronological interleaving: seeded alternate u/a/u/a/u
    chron = []
    for i, content in enumerate(seeded):
        chron.append(("user" if i % 2 == 0 else "assistant", content))
    chron.append(("user", live_text))
    expected = "\n".join(
        f"{'Learner' if role == 'user' else 'You'}: {snippet(content)}"
        for role, content in chron
    )
    assert arc == expected, "short-session arc diverged from pre-fix bytes:\n" + repr(
        (arc, expected)
    )
    assert "omitted" not in arc