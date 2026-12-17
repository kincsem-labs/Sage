"""Prompt-assembly helpers extracted from turn.py (R-05 slice A).

Everything in this module is a PURE, side-effect-free transformation or a
read-only SQL fetch: no yields, no writes, no mixin state. turn()'s orchestrator
delegates here so the god-generator sheds its prompt-construction bulk without
any control-flow change. Function bodies were moved VERBATIM from turn.py; the
conversation-arc pins (test_conversation_arc*.py) freeze the exact rendered
digest and must stay green through any edit here.
"""

from __future__ import annotations

import sqlite3

from app.db import rows_to_dicts
from app.llm.messages import format_location

# Bound on the conversation-arc digest (PERF-03): the full-history reload grew
# linearly per turn, so prompt cost was quadratic over a long session and
# eventually overflowed context. Only the most recent N complete messages are
# rendered; older history collapses into one "(K earlier messages omitted)"
# prefix line so the model still knows prior history exists.
# Re-exported from turn.py so `turn_module.CONVERSATION_ARC_MAX_MESSAGES` keeps
# resolving for the arc pins (historical import path).
CONVERSATION_ARC_MAX_MESSAGES = 150

# Non-blank message predicate that ALSO strips tabs/newlines: SQLite's TRIM()
# without a charset argument strips ONLY spaces, so a tab-only or newline-only
# message slipped past the blank filter and rendered a near-empty line in the
# conversation-arc digest. Two-arg TRIM(x, charset) removes exactly those
# leading/trailing characters; interior spacing and real content are untouched.
_NONBLANK_CONTENT_SQL = (
    "TRIM(COALESCE(content,''), char(9)||char(10)||char(13)||' ') != ''"
)


def build_meta_chunks(chunks: list[dict]) -> list[dict]:
    """Citation-ready chunk descriptors for the SSE meta event (verbatim move)."""
    return [
        {
            "chunk_id": c["id"],
            "file_name": c.get("file_name") or "?",
            "location": format_location(c),
            "preview": (c.get("text") or "")[:120],
        }
        for c in chunks
    ]


def fetch_history_messages(conn: sqlite3.Connection, session_id: str) -> list[dict]:
    """Real conversation rows for the model, oldest-first (verbatim move).

    session.model_dump() carries no messages key, so callers assign these onto
    session_dict["messages"]; partial + blank filtering happens downstream in
    build_chat_messages.
    """
    history_rows = rows_to_dicts(
        conn.execute(
            "SELECT role, content, partial FROM messages "
            "WHERE session_id = ? ORDER BY created_at DESC LIMIT 80",
            (session_id,),
        )
    )
    return list(reversed(history_rows))


def build_conversation_arc(conn: sqlite3.Connection, session_id: str) -> str:
    """Compact digest of the session so the model always knows the story.

    Bounded at the SQL layer (PERF-03): previously EVERY turn fetched ALL
    session messages, making prompt cost grow linearly per turn (quadratic
    cumulatively) and eventually overflow context. Now only the most recent
    CONVERSATION_ARC_MAX_MESSAGES complete messages are fetched (newest-first
    via the session index, then reversed here), and one cheap COUNT collapses
    the rest into a single prefix line. For sessions shorter than the bound the
    arc bytes are unchanged from the unbounded version.

    Byte-identity contract: test_conversation_arc_snapshot.py freezes the exact
    rendered digest; do not alter formatting here without updating those pins.
    """
    arc_total_row = conn.execute(
        "SELECT COUNT(*) AS n FROM messages "
        "WHERE session_id = ? AND partial = 0 AND "
        + _NONBLANK_CONTENT_SQL,
        (session_id,),
    ).fetchone()
    arc_rows = conn.execute(
        "SELECT role, content FROM messages "
        "WHERE session_id = ? AND partial = 0 AND "
        + _NONBLANK_CONTENT_SQL + " "
        "ORDER BY created_at DESC, rowid DESC LIMIT ?",
        (session_id, CONVERSATION_ARC_MAX_MESSAGES),
    ).fetchall()
    arc_lines = []
    arc_omitted = max(int(arc_total_row["n"]) - len(arc_rows), 0)
    if arc_omitted:
        arc_lines.append(f"({arc_omitted} earlier messages omitted)")
    # reverse the newest-first window back to chronological order;
    # rowid breaks timestamp ties deterministically (insertion
    # order), so equal-millisecond rows render oldest-first
    for row in reversed(arc_rows):
        role = "Learner" if row["role"] == "user" else "You"
        content = (row["content"] or "").replace("\n", " ")
        # first sentence-ish snippet per message keeps it compact
        snippet = content[:160] + ("…" if len(content) > 160 else "")
        arc_lines.append(f"{role}: {snippet}")
    return "\n".join(arc_lines)


def summarize_pending_questions(pending_rows) -> list[dict]:
    """Trim pending quiz questions down to the ids/kinds/stems prompts need."""
    return [
        {
            "id": row["id"],
            "kind": row["kind"],
            "question": (row["question"] or "")[:140],
        }
        for row in pending_rows
    ]