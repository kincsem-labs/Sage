"""Single owner of quiz_questions SQL (audit item R-07 slice A).

Before this module the "fetch a question row by id+session" query was written
verbatim three times -- learning.py (two spots), teach.py (_fetch_question),
plus a variant in llm/tools/actions.py -- and pending/delete/insert/stems
helpers lived as private methods scattered across LearningService. Any change
to the schema or to IDK-option appending had to be found in every copy. This
module owns those statements exactly once; services delegate to it.

Slice A scope is DELIBERATELY narrow: pure-SQL accessors moved verbatim (the
queries are byte-for-byte identical to what they replaced, same ORDER BY, same
IDK append, same commit points). The four generate_* generator BODIES stay in
learning.py for now -- their per-kind logic genuinely diverges (final does
probe-replay + stem dedup, check stamps topic and flips phase inside grading,
notes seeds from learner questions rather than chunks), and collapsing them
behind flag parameters would hide real behavior rather than remove duplication.
That stays deferred until per-kind differences are better understood.
"""
from __future__ import annotations

import json
import sqlite3

from app.db import rows_to_dicts
from app.models import QuizQuestionInput
from app.services.domain import IDK_OPTION
from app.services.sessions.rows import question_dict
from app.util import new_id, utc_now


class QuestionStore:
    """Every statement touching quiz_questions goes through here."""

    def __init__(self, conn: sqlite3.Connection) -> None:
        self.conn = conn

    # -- reads ---------------------------------------------------------------

    def fetch(self, session_id: str, question_id: str) -> dict | None:
        """Row -> dict for one question in one session, or None if absent."""
        row = self.conn.execute(
            "SELECT * FROM quiz_questions WHERE id = ? AND session_id = ?",
            (question_id, session_id),
        ).fetchone()
        return dict(row) if row is not None else None

    def fetch_api(self, session_id: str, question_id: str) -> dict:
        """Same lookup but rendered through question_dict (API wire shape)."""
        row = self.conn.execute(
            "SELECT * FROM quiz_questions WHERE id = ? AND session_id = ?",
            (question_id, session_id),
        ).fetchone()
        return question_dict(row)

    def pending(self, session_id: str, kind: str) -> list[dict]:
        rows = rows_to_dicts(
            self.conn.execute(
                "SELECT * FROM quiz_questions WHERE session_id = ? AND kind = ? AND status = 'pending' "
                "ORDER BY created_at, rowid",
                (session_id, kind),
            )
        )
        return [question_dict(row) for row in rows]

    def recent_stems(self, session_id: str, limit: int = 6) -> list[str]:
        rows = self.conn.execute(
            "SELECT TRIM(question) AS question FROM quiz_questions "
            "WHERE session_id = ? AND question IS NOT NULL AND TRIM(question) != '' "
            "ORDER BY created_at DESC, rowid DESC LIMIT ?",
            (session_id, limit),
        ).fetchall()
        return [r["question"] for r in rows if r["question"]]

    def final_stems_raw(self, session_id: str) -> list[str]:
        """Raw (un-normalized) stems of answered-or-pending final questions."""
        rows = self.conn.execute(
            "SELECT TRIM(question) AS question FROM quiz_questions "
            "WHERE session_id = ? AND kind = 'final' AND question IS NOT NULL AND TRIM(question) != ''",
            (session_id,),
        ).fetchall()
        return [r["question"] for r in rows if r["question"]]

    # -- writes --------------------------------------------------------------

    def insert(
        self,
        session_id: str,
        kind: str,
        question: QuizQuestionInput,
        source_ref: str | None = None,
    ) -> str:
        question_id = new_id()
        now = utc_now()
        options = list(question.options) + [IDK_OPTION]
        self.conn.execute(
            "INSERT INTO quiz_questions (id, session_id, kind, topic, difficulty, question, options_json, correct_index, explanation, source_ref, status, created_at) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, 'pending', ?)",
            (
                question_id,
                session_id,
                kind,
                question.topic,
                question.difficulty,
                question.question,
                json.dumps(options),
                question.correct_index,
                question.explanation,
                source_ref,
                now,
            ),
        )
        self.conn.commit()
        return question_id

    def delete_pending(self, session_id: str, kind: str) -> None:
        self.conn.execute(
            "DELETE FROM quiz_questions WHERE session_id = ? AND kind = ? AND status = 'pending'",
            (session_id, kind),
        )
        self.conn.commit()
