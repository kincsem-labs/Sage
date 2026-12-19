from __future__ import annotations

import hashlib
import json
import sqlite3
from typing import Any

from app.config import Settings
from app.db import row_to_dict, rows_to_dicts
from app.errors import NotFoundError
from app.models import Message, Session
from app.services.files import FileService
from app.services.domain import CONTINUE_MARKER  # R-01 canonical
from app.services.mastery import summarize_mastery
from app.services.retrieval import (
    Retriever,
    bound_retrieval_candidates,
    get_selection_memo,
)
from app.services.sessions.rows import plan_node_dict, question_dict
from app.services.sessions.turn import TurnMixin
from app.util import new_id, utc_now


def _corpus_fingerprint(chunks: list[dict]) -> str:
    """Stable digest of a candidate corpus for selection memoization.

    Keys on ``file.updated_at`` (not chunk text): any re-ingest or library
    change bumps it, so a cached selection can never be served for a changed
    corpus. Chunks without identity metadata fall back to a content hash of
    their fields, which is still exact for hand-built inputs.
    """
    parts: list[str] = []
    seen: set[tuple] = set()
    for chunk in chunks:
        file_id = chunk.get("file_id")
        version = chunk.get("file_updated_at")
        if version is not None:
            key = (file_id, version)
            if key not in seen:
                seen.add(key)
                parts.append(f"F{key[0]}@{key[1]}")
        else:
            # no version metadata: hash the chunk's own content so the
            # fingerprint still changes when the data does
            digest = hashlib.sha256(
                repr(
                    (
                        chunk.get("id"),
                        file_id,
                        chunk.get("chunk_index"),
                        chunk.get("text"),
                        chunk.get("unicode_text"),
                        chunk.get("section"),
                    )
                ).encode("utf-8", "replace")
            ).hexdigest()[:16]
            parts.append(f"C{digest}")
    return hashlib.sha256("\n".join(parts).encode()).hexdigest()[:32]


# QA-L2: minimum age (seconds) before an empty partial=1 assistant row counts
# as an orphan eligible for the load-time sweep. Must sit comfortably above
# the turn wall-clock budget (300s in turn.py) plus retry/idle-window slack,
# so a LIVE turn's placeholder marker is never swept underneath it. Rows
# younger than this stay untouched; anything older is garbage no retry flow
# can claim (persist_partial_content only ever writes NON-empty text).
# Liveness era: turn.py's budget is now liveness-aware, so a legitimately
# ACTIVE turn may run past this grace window. Those turns protect their
# marker with a heartbeat (TurnMixin._heartbeat_partial_marker, fired on
# every tool-progress tick): the sweep measures the marker's LAST touch, so
# a live turn's row ages out only after real silence, never mid-work.
GHOST_SWEEP_GRACE_SECONDS = 900.0


def _sweep_cutoff(now_utc_iso: str) -> str | None:
    """UTC-Z timestamp GHOST_SWEEP_GRACE_SECONDS before ``now_utc_iso``.

    Same isoformat(timespec=milliseconds)+Z layout as util.utc_now(), so the
    plain string compare in SQL orders correctly. Unparseable input yields
    None and the caller MUST skip the sweep: failing toward 'delete nothing'
    keeps a malformed clock/format from ever destroying a live turn's marker.
    """
    from datetime import datetime, timedelta, timezone

    try:
        stamp = datetime.fromisoformat(now_utc_iso.replace("Z", "+00:00"))
    except (ValueError, AttributeError):
        return None
    cutoff = stamp.astimezone(timezone.utc) - timedelta(seconds=GHOST_SWEEP_GRACE_SECONDS)
    return cutoff.isoformat(timespec="milliseconds").replace("+00:00", "Z")


PHASES = (
    "setup",
    "probe",
    "plan",
    "teach",
    "check",
    "remediate",
    "final_quiz",
    "complete",
)

GROUNDING_MODES: set[str] = {"strict", "grounded"}


class SessionService(TurnMixin):
    def __init__(self, conn: sqlite3.Connection, settings: Settings) -> None:
        self.conn = conn
        self.settings = settings
        self.files = FileService(conn, settings)
        self.retriever = Retriever()

    def create(
        self,
        goal: str,
        file_ids: list[str],
        grounding_mode: str = "grounded",
    ) -> Session:
        if grounding_mode not in GROUNDING_MODES:
            raise ValueError(f"grounding_mode must be one of {GROUNDING_MODES}")
        session_id = new_id()
        now = utc_now()
        self.conn.execute(
            """
            INSERT INTO sessions (id, title, goal, phase, grounding_mode,
                                  file_ids_json, created_at, updated_at)
            VALUES (?, ?, ?, 'setup', ?, ?, ?, ?)
            """,
            (
                session_id,
                goal[:80],
                goal,
                grounding_mode,
                json.dumps(file_ids),
                now,
                now,
            ),
        )
        self.conn.commit()
        return self.get(session_id)

    def get(self, session_id: str) -> Session:
        row = self.conn.execute(
            "SELECT * FROM sessions WHERE id = ?", (session_id,)
        ).fetchone()
        session = row_to_dict(row)
        if session is None:
            raise NotFoundError("session", session_id)
        return self._to_session(session)

    def list(self, limit: int | None = None) -> list[Session]:
        # PERF-09: the limit is pushed into SQL so SQLite stops at the index
        # boundary instead of materializing every session row and slicing in
        # Python. The endpoint contract only exposes ``limit`` (no offset or
        # cursor), so a simple LIMIT is the whole story; ORDER BY updated_at
        # DESC rides idx_sessions_updated (#47) and its tie order (index key +
        # rowid) is unchanged by LIMIT, so the returned prefix is identical to
        # what the old load-all-then-slice path produced. Non-positive limits
        # keep the historical "no cap" meaning; None means all rows.
        sql = "SELECT * FROM sessions ORDER BY updated_at DESC"
        params: tuple = ()
        if limit is not None and limit > 0:
            sql += " LIMIT ?"
            params = (limit,)
        rows = self.conn.execute(sql, params).fetchall()
        return [self._to_session(dict(r)) for r in rows]

    def sweep_stale_empty_partials(self, session_id: str) -> int:
        """Delete orphaned STALE empty placeholder assistant rows (QA-L2).

        Belt-and-braces under the eager ASGI close: on a mid-stream disconnect
        the turn generator's finally discards its own marker, but crash kills
        between save_partial_marker and that finally -- plus any ghosts
        predating this deploy -- can still strand rows at role='assistant',
        partial=1, blank content. Those render as blank bubbles on reload.
        Rows younger than GHOST_SWEEP_GRACE_SECONDS stay untouched (a live
        turn may legitimately hold its marker); the same TRIM(content)=''
        predicate discard_empty_partial uses defines 'blank'. Probes with
        LIMIT 1 first so clean sessions cost one indexed read, never a
        DELETE+commit. Unparseable clock -> no sweep ever (fail toward
        'delete nothing'). Returns the deleted count.
        """
        cutoff = _sweep_cutoff(utc_now())
        if cutoff is None:
            return 0
        orphan = self.conn.execute(
            "SELECT 1 AS hit FROM messages WHERE session_id = ? "
            "AND role = 'assistant' AND partial = 1 AND TRIM(content) = '' "
            "AND created_at <= ? LIMIT 1",
            (session_id, cutoff),
        ).fetchone()
        if orphan is None:
            return 0
        cursor = self.conn.execute(
            "DELETE FROM messages WHERE session_id = ? "
            "AND role = 'assistant' AND partial = 1 AND TRIM(content) = '' "
            "AND created_at <= ?",
            (session_id, cutoff),
        )
        self.conn.commit()
        return max(cursor.rowcount, 0)

    def load_full(
        self,
        session_id: str,
        *,
        limit: int | None = None,
        since: str | None = None,
    ) -> dict[str, Any]:
        """Full session payload, optionally bounded for reconnect-friendly loads.

        Defaults reproduce the historical unbounded payload exactly (SAGE-PERF-05
        bounds were deliberately deferred from the retrieval-caches batch).
        ``limit`` returns at most that many of the most recent visible
        messages; ``since`` is a message id cursor — only messages strictly
        after it (chronologically) are returned, which lets the UI pull deltas
        instead of refetching history. ``messages_total`` reports the visible
        count before bounding so callers can detect truncation.

        QA-L2: stale orphaned empty partial markers (older than the grace
        window) are swept here, at session-message-load time, so post-crash
        or pre-deploy ghosts never resurface as blank bubbles on reload.
        Live-turn markers are inside the grace window and untouched.
        """
        session = self.get(session_id)

        self.sweep_stale_empty_partials(session_id)

        # SPACE-ONLY partial rows must stay invisible too (QA-L2): the bare
        # content != '' test let ' ' placeholders through and the frontend
        # rendered them as blank bubbles. TRIM() is SQLite's space-trim --
        # the SAME predicate discard_empty_partial uses. Partial rows holding
        # real text remain visible for the retry flow, same as before.
        base_where = "session_id = ? AND (partial = 0 OR TRIM(content) != '')"
        total_row = self.conn.execute(
            f"SELECT COUNT(*) AS n FROM messages WHERE {base_where}", (session_id,)
        ).fetchone()
        messages_total = total_row["n"] if total_row else 0

        where = base_where
        params: list[Any] = [session_id]
        if since is not None:
            anchor = self.conn.execute(
                "SELECT created_at, rowid FROM messages WHERE id = ? AND session_id = ?",
                (since, session_id),
            ).fetchone()
            if anchor is None:
                raise NotFoundError("message", since)
            where += " AND (created_at > ? OR (created_at = ? AND rowid > ?))"
            params.extend(
                (anchor["created_at"], anchor["created_at"], anchor["rowid"])
            )
        if limit is not None:
            rows = self.conn.execute(
                f"SELECT * FROM messages WHERE {where} "
                "ORDER BY created_at DESC, rowid DESC LIMIT ?",
                (*params, limit),
            ).fetchall()
            messages = [dict(row) for row in reversed(rows)]
        else:
            messages = rows_to_dicts(
                self.conn.execute(
                    f"SELECT * FROM messages WHERE {where} "
                    "ORDER BY created_at, rowid",
                    params,
                )
            )
        plan = [
            plan_node_dict(row)
            for row in rows_to_dicts(
                self.conn.execute(
                    "SELECT * FROM plan_nodes WHERE session_id = ? ORDER BY position, rowid",
                    (session_id,),
                )
            )
        ]
        quiz = [
            question_dict(row)
            for row in rows_to_dicts(
                self.conn.execute(
                    "SELECT * FROM quiz_questions WHERE session_id = ? "
                    "ORDER BY created_at, rowid",
                    (session_id,),
                )
            )
        ]
        mastery = rows_to_dicts(
            self.conn.execute(
                "SELECT * FROM mastery_topics WHERE session_id = ? ORDER BY label",
                (session_id,),
            )
        )
        preferences = (
            row_to_dict(
                self.conn.execute(
                    "SELECT depth, pacing, style, notes, updated_at FROM preferences WHERE id = 1"
                ).fetchone()
            )
            or {}
        )
        # PERF-05: one IN(...) query for every selected file instead of one
        # SELECT per id (N+1). Positional alignment keeps output order stable;
        # ids that no longer resolve render the same "(deleted)" placeholder.
        records = self.files.get_many(session.file_ids)
        selected_files = [
            record.model_dump()
            if record is not None
            else {"id": file_id, "status": "missing", "display_name": "(deleted)"}
            for file_id, record in zip(session.file_ids, records)
        ]

        return {
            "session": session.model_dump(),
            "messages": [self._message_dict(m) for m in messages],
            "messages_total": messages_total,
            "plan": plan,
            "quiz": quiz,
            "mastery": mastery,
            "preferences": preferences,
            "selected_files": selected_files,
        }

    def delete(self, session_id: str) -> None:
        self.get(session_id)
        self.conn.execute("DELETE FROM sessions WHERE id = ?", (session_id,))
        # mastery_topics has no foreign key, so the cascade never reaches it
        self.conn.execute(
            "DELETE FROM mastery_topics WHERE session_id = ?", (session_id,)
        )
        self.conn.commit()

    def set_phase(self, session_id: str, phase: str) -> None:
        if phase not in PHASES:
            raise ValueError(f"unknown phase: {phase!r}")
        now = utc_now()
        self.conn.execute(
            "UPDATE sessions SET phase = ?, updated_at = ? WHERE id = ?",
            (phase, now, session_id),
        )
        self.conn.commit()

    def select_files(self, session_id: str, file_ids: list[str]) -> Session:
        self.get(session_id)
        now = utc_now()
        self.conn.execute(
            "UPDATE sessions SET file_ids_json = ?, updated_at = ? WHERE id = ?",
            (json.dumps(file_ids), now, session_id),
        )
        self.conn.commit()
        return self.get(session_id)

    def update_grounding(self, session_id: str, mode: str) -> Session:
        if mode not in GROUNDING_MODES:
            raise ValueError(f"grounding_mode must be one of {GROUNDING_MODES}")
        self.get(session_id)
        now = utc_now()
        self.conn.execute(
            "UPDATE sessions SET grounding_mode = ?, updated_at = ? WHERE id = ?",
            (mode, now, session_id),
        )
        self.conn.commit()
        return self.get(session_id)

    def update_title(self, session_id: str, title: str) -> Session:
        session = self.get(session_id)
        clean_title = " ".join(title.split()).strip()[:80]
        if not clean_title:
            clean_title = session.goal[:80]
        now = utc_now()
        self.conn.execute(
            "UPDATE sessions SET title = ?, updated_at = ? WHERE id = ?",
            (clean_title, now, session_id),
        )
        self.conn.commit()
        return self.get(session_id)

    def _to_session(self, row: dict) -> Session:
        try:
            file_ids = json.loads(row.get("file_ids_json") or "[]")
        except (json.JSONDecodeError, TypeError):
            file_ids = []
        return Session(
            id=row["id"],
            title=row.get("title"),
            goal=row["goal"],
            phase=row.get("phase", "setup"),
            grounding_mode=row.get("grounding_mode", "grounded"),
            current_node_id=row.get("current_node_id"),
            nodes_since_check=row.get("nodes_since_check", 0),
            file_ids=file_ids,
            created_at=row["created_at"],
            updated_at=row["updated_at"],
        )

    @staticmethod
    def _message_dict(row: dict) -> Message:
        try:
            citations = json.loads(row.get("citations_json") or "[]")
        except (json.JSONDecodeError, TypeError):
            citations = []
        actions: list = []
        payload = row.get("payload_json")
        if payload:
            try:
                actions = json.loads(payload).get("actions") or []
            except (json.JSONDecodeError, TypeError, AttributeError):
                actions = []
        return Message(
            id=row["id"],
            session_id=row["session_id"],
            client_msg_id=row.get("client_msg_id"),
            role=row["role"],
            kind=row.get("kind", "text"),
            content=row["content"],
            citations=citations,
            actions=actions,
            partial=row.get("partial", 0),
            created_at=row["created_at"],
        )

    def _rank_chunks_sync(
        self, chunks: list[dict], query: str
    ) -> list[dict]:
        """Rank a candidate corpus (post-cap) lexically, then semantically.

        Shared by the sync and async selection paths so both produce identical
        results. Falls back to plain lexical scoring when hybrid ranking fails.
        """
        try:
            from app.services.hybrid import select_hybrid

            return select_hybrid(
                chunks,
                query,
                budget=self.settings.context_chunk_budget,
                per_file_cap=3,
                settings=self.settings,
            )
        except Exception:
            # Last-resort fallback: plain lexical score (bounded, never raises).
            try:
                return self.retriever.select(
                    chunks,
                    query,
                    budget=self.settings.context_chunk_budget,
                    per_file_cap=3,
                )
            except Exception:
                return []

    async def _rank_chunks_async(
        self, chunks: list[dict], query: str
    ) -> list[dict]:
        """Async twin of ``_rank_chunks_sync`` (embedding leg off-loop)."""
        try:
            from app.services.hybrid import async_select_hybrid

            return await async_select_hybrid(
                chunks,
                query,
                budget=self.settings.context_chunk_budget,
                per_file_cap=3,
                settings=self.settings,
            )
        except Exception:
            try:
                return self.retriever.select(
                    chunks,
                    query,
                    budget=self.settings.context_chunk_budget,
                    per_file_cap=3,
                )
            except Exception:
                return []

    def _prepare_candidates(self, session: Session) -> list[dict]:
        """Load the session's ready+paired corpus, capped for ranking.

        The cap is deterministic and a no-op for corpora within
        RETRIEVAL_MAX_CANDIDATES. (Both callers dropped the ready-ids half;
        the chain itself now lives in FileService.chunks_for_session.)
        """
        all_chunks = self.files.chunks_for_session(session.file_ids)
        return bound_retrieval_candidates(all_chunks)

    def select_chunks_for_memo_key(
        self, chunks: list[dict], session: Session, user_text: str
    ) -> tuple:
        fingerprint = _corpus_fingerprint(chunks)
        query = f"{session.goal}\n{user_text}"
        return (fingerprint, self.settings.context_chunk_budget, query)

    def select_chunks_for(self, session: Session, user_text: str) -> list[dict]:
        candidates = self._prepare_candidates(session)
        key = self.select_chunks_for_memo_key(candidates, session, user_text)
        memo = get_selection_memo()
        hit = memo.get(key)
        if hit is not None:
            # shallow copy: cached lists are shared immutable values; callers
            # must never see (or mutate) the stored instance itself
            return list(hit)
        query = f"{session.goal}\n{user_text}"
        selected = self._rank_chunks_sync(candidates, query)
        memo.put(key, selected)
        return list(selected)

    async def select_chunks_for_async(
        self, session: Session, user_text: str
    ) -> list[dict]:
        """Async selection path used by the live turn pipeline.

        Same corpus load, cap, and memoization as ``select_chunks_for``; only the
        embedding round-trip differs (runs on a worker thread via
        ``async_select_hybrid`` so the event loop keeps serving other streams).
        """
        candidates = self._prepare_candidates(session)
        key = self.select_chunks_for_memo_key(candidates, session, user_text)
        memo = get_selection_memo()
        hit = memo.get(key)
        if hit is not None:
            return list(hit)
        query = f"{session.goal}\n{user_text}"
        selected = await self._rank_chunks_async(candidates, query)
        memo.put(key, selected)
        return list(selected)

    def mastery_summary(self, session_id: str) -> str:
        return summarize_mastery(self.conn, session_id)

    def save_partial_marker(
        self, session_id: str, client_msg_id: str
    ) -> tuple[dict | None, bool]:
        existing = self.conn.execute(
            "SELECT * FROM messages WHERE session_id = ? AND client_msg_id = ?",
            (session_id, client_msg_id),
        ).fetchone()
        if existing is not None:
            return row_to_dict(existing), False

        message_id = new_id()
        now = utc_now()
        self.conn.execute(
            """
            INSERT INTO messages (id, session_id, client_msg_id, role, kind,
                                  content, citations_json, partial, created_at)
            VALUES (?, ?, ?, 'assistant', 'text', '', '[]', 1, ?)
            """,
            (message_id, session_id, client_msg_id, now),
        )
        self.conn.commit()
        row = self.conn.execute(
            "SELECT * FROM messages WHERE id = ?", (message_id,)
        ).fetchone()
        return row_to_dict(row), True

    def persist_user_message(self, session_id: str, content: str) -> Message:
        # hidden continue markers never persist as visible history; the model
        # sees the advancement server-side and the UI hides the bubble
        if content.strip() == CONTINUE_MARKER:
            content = "(continue)"
        now = utc_now()
        self.conn.execute(
            """
            INSERT INTO messages (id, session_id, role, kind, content,
                                  citations_json, partial, created_at)
            VALUES (?, ?, 'user', 'text', ?, '[]', 0, ?)
            """,
            (new_id(), session_id, content, now),
        )
        self.conn.execute(
            "UPDATE sessions SET updated_at = ? WHERE id = ?", (now, session_id)
        )
        self.conn.commit()
        row = self.conn.execute(
            "SELECT * FROM messages WHERE session_id = ? AND role = 'user' "
            "ORDER BY created_at DESC, rowid DESC LIMIT 1",
            (session_id,),
        ).fetchone()
        return self._message_dict(row_to_dict(row) or {})

    def persist_message(
        self,
        session_id: str,
        client_msg_id: str,
        content: str,
        citations: list[str],
    ) -> Message:
        now = utc_now()
        self.conn.execute(
            """
            UPDATE messages
            SET content = ?, citations_json = ?, partial = 0, created_at = ?
            WHERE session_id = ? AND client_msg_id = ?
            """,
            (content, json.dumps(citations), now, session_id, client_msg_id),
        )
        self.conn.execute(
            "UPDATE sessions SET updated_at = ? WHERE id = ?", (now, session_id)
        )
        self.conn.commit()
        row = self.conn.execute(
            "SELECT * FROM messages WHERE session_id = ? AND client_msg_id = ?",
            (session_id, client_msg_id),
        ).fetchone()
        return self._message_dict(row_to_dict(row) or {})

    def persist_partial_content(
        self, session_id: str, client_msg_id: str, content: str
    ) -> None:
        if not content:
            return
        now = utc_now()
        self.conn.execute(
            "UPDATE messages SET content = ?, created_at = ? "
            "WHERE session_id = ? AND client_msg_id = ? AND partial = 1",
            (content, now, session_id, client_msg_id),
        )
        self.conn.commit()

    def touch_partial_marker(self, session_id: str, client_msg_id: str) -> None:
        """Refresh a LIVE turn's blank marker row so the QA-L2 sweep spares it.

        Liveness era: turn.py's budget is liveness-aware, so a legitimately
        ACTIVE turn may outlive GHOST_SWEEP_GRACE_SECONDS. The sweep keys on
        created_at age, so this touch re-stamps the marker whenever the turn
        demonstrates activity; a truly dead (crashed) turn stops being
        touched and ages out exactly as before. Predicate matches the sweep
        ('' content, partial=1) so finalized rows and rows holding real
        partial text are NEVER modified here, even if called late.
        """
        now = utc_now()
        self.conn.execute(
            "UPDATE messages SET created_at = ? "
            "WHERE session_id = ? AND client_msg_id = ? AND role = 'assistant' "
            "AND partial = 1 AND TRIM(content) = ''",
            (now, session_id, client_msg_id),
        )
        self.conn.commit()

    def discard_empty_partial(self, session_id: str, client_msg_id: str) -> bool:
        """Delete a placeholder assistant row that never received content.

        Cancelled or empty-completion turns would otherwise leave
        role='assistant', content='', partial=1 rows behind forever. Rows
        holding real partial text stay (the retry flow depends on them);
        finalized rows (partial=0) are immune via the WHERE clause.
        """
        cursor = self.conn.execute(
            "DELETE FROM messages WHERE session_id = ? AND client_msg_id = ? "
            "AND role = 'assistant' AND partial = 1 AND TRIM(content) = ''",
            (session_id, client_msg_id),
        )
        self.conn.commit()
        return cursor.rowcount > 0

    def find_message(self, session_id: str, client_msg_id: str) -> dict | None:
        row = self.conn.execute(
            "SELECT * FROM messages WHERE session_id = ? AND client_msg_id = ?",
            (session_id, client_msg_id),
        ).fetchone()
        return row_to_dict(row)
