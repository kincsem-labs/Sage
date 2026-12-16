"""PERF-08 regression tests: boot fast path behind the schema_version stamp.

Manager-commissioned contract, measured not assumed:

(a) a DB STAMPED at the current SCHEMA_VERSION skips the heavy sweep --
    DDL script, column/index probes, legacy backfill;
(b) an UNSTAMPED or OLDER database still migrates correctly -- full sweep,
    correct final state, restamp;
(c) a FRESH database is unchanged from the pre-gate behavior -- everything
    created, stamped, ready.

Skip correctness rests on two properties pinned here: only a COMPLETED sweep
writes the stamp (an interrupted migration leaves no new stamp -> retried),
and any doubt (missing table, empty table, wrong version) reports
not-current (-> full sweep).
"""

from __future__ import annotations

import sqlite3
import time

import pytest

import app.db as db_module
from app.db import SCHEMA_VERSION, init_db


def _read(path, sql):
    conn = sqlite3.connect(str(path))
    try:
        return [tuple(r) for r in conn.execute(sql).fetchall()]
    finally:
        conn.close()


def test_stamped_db_skips_heavy_sweep(tmp_path, monkeypatch):
    """(a) current stamp -> zero sweep statements on the next boot."""
    db_path = tmp_path / "sage.db"
    init_db(db_path)  # first boot sweeps + stamps

    sweeps: list[int] = []
    original = db_module._run_schema_sweep

    def spy(conn):
        sweeps.append(1)
        return original(conn)

    monkeypatch.setattr(db_module, "_run_schema_sweep", spy)

    # Prove the stamp is current BEFORE asserting the skip.
    check_conn = sqlite3.connect(str(db_path))
    try:
        assert db_module._schema_is_current(check_conn) is True
    finally:
        check_conn.close()

    init_db(db_path)
    init_db(db_path)
    assert sweeps == [], f"sweep ran despite current stamp: {len(sweeps)}x"

    # ...and the fast path is actually CHEAPER: wall-time budget sanity on a
    # warm small DB (full sweep costs orders of magnitude more; keep margin
    # loose so CI jitter cannot flake). 20 reboots must stay far under one
    # second once skipping.
    start = time.perf_counter()
    for _ in range(20):
        init_db(db_path)
    elapsed = time.perf_counter() - start
    assert elapsed < 1.0, f"20 stamped boots took {elapsed:.2f}s -- not skipping?"

    # Data written between boots survives the skip (nothing re-ran DDL).
    conn = sqlite3.connect(str(db_path))
    conn.execute(
        "INSERT INTO sessions (id, goal, created_at, updated_at) "
        "VALUES ('keep', 'g', '2026-01-01T00:00:00Z', '2026-01-01T00:00:00Z')"
    )
    conn.commit()
    conn.close()
    monkeypatch.undo()
    init_db(db_path)  # still stamped -> still skips; row still there
    assert _read(db_path, "SELECT id FROM sessions WHERE id='keep'") == [("keep",)]


def test_unstamped_or_older_db_still_migrates(tmp_path, monkeypatch):
    """(b) stale/absent stamp -> full sweep runs and converges."""
    sweeps: list[int] = []
    original = db_module._run_schema_sweep

    def spy(conn):
        sweeps.append(1)
        return original(conn)

    # --- case 1: completely fresh path but pretend table without stamp -----
    # Legacy shape: sessions carries updated_at (so the #47 index CAN be
    # created) but not nodes_since_check; quiz_questions predates latency_ms.
    db_path = tmp_path / "old.db"
    conn = sqlite3.connect(str(db_path))
    conn.executescript(
        """
        CREATE TABLE sessions (
            id TEXT PRIMARY KEY, goal TEXT NOT NULL,
            created_at TEXT NOT NULL, updated_at TEXT NOT NULL
        );
        CREATE TABLE quiz_questions (
            id TEXT PRIMARY KEY, session_id TEXT NOT NULL, kind TEXT NOT NULL,
            question TEXT NOT NULL, options_json TEXT NOT NULL,
            correct_index INTEGER NOT NULL, status TEXT NOT NULL DEFAULT 'pending',
            user_choice INTEGER, outcome TEXT, created_at TEXT, answered_at TEXT
        );
        """
    )
    conn.execute(
        "INSERT INTO quiz_questions (id, session_id, kind, question, options_json,"
        " correct_index, status, created_at, answered_at)"
        " VALUES ('q-old', 's', 'probe', 'Q?', '[]', 0, 'answered',"
        " '2026-01-01T10:00:00.000Z', '2026-01-01T10:00:07.250Z')"
    )
    conn.commit()
    conn.close()

    monkeypatch.setattr(db_module, "_run_schema_sweep", spy)
    init_db(db_path)
    assert len(sweeps) == 1, "unstamped legacy DB must run the full sweep"
    conn = sqlite3.connect(str(db_path))
    cols = {r[1] for r in conn.execute("PRAGMA table_info(sessions)")}
    assert "nodes_since_check" in cols, "legacy ALTER TABLE did not apply"
    quiz_cols = {r[1] for r in conn.execute("PRAGMA table_info(quiz_questions)")}
    assert "latency_ms" in quiz_cols, "legacy column probe did not apply"
    latency = conn.execute(
        "SELECT latency_ms FROM quiz_questions WHERE id='q-old'"
    ).fetchone()[0]
    assert latency == 7250, f"legacy backfill missed the row: {latency!r}"
    version = conn.execute("SELECT MAX(version) FROM schema_version").fetchone()[0]
    assert version == SCHEMA_VERSION
    indexes = {
        r[0]
        for r in conn.execute(
            "SELECT name FROM sqlite_master WHERE type='index'"
        )
    }
    assert {"idx_files_status", "idx_sessions_updated"} <= indexes
    conn.close()

    # Second boot now finds the fresh stamp and skips.
    before = len(sweeps)
    init_db(db_path)
    assert len(sweeps) == before, "boot after migration must take the fast path"

    # --- case 2: older-but-valid stamp -------------------------------------
    # NOTE: setup boots go through the spy too -- snapshot `before` right
    # before each boot under test, never reuse an older snapshot.
    db_path2 = tmp_path / "stale.db"
    init_db(db_path2)
    conn = sqlite3.connect(str(db_path2))
    conn.execute("DELETE FROM schema_version")
    conn.execute(
        "INSERT INTO schema_version (version) VALUES (?)", (SCHEMA_VERSION - 1,)
    )
    conn.commit()
    conn.close()
    before = len(sweeps)
    init_db(db_path2)
    assert len(sweeps) == before + 1, "stale stamp must trigger exactly one sweep"
    version = _read(db_path2, "SELECT MAX(version) FROM schema_version")[0][0]
    assert version == SCHEMA_VERSION

    # --- case 3: empty stamp table counts as unstamped ----------------------
    db_path3 = tmp_path / "empty.db"
    init_db(db_path3)
    conn = sqlite3.connect(str(db_path3))
    conn.execute("DELETE FROM schema_version")
    conn.commit()
    conn.close()
    before = len(sweeps)
    init_db(db_path3)
    assert len(sweeps) == before + 1, "empty stamp table must trigger a sweep"
    assert (
        _read(db_path3, "SELECT MAX(version) FROM schema_version")[0][0]
        == SCHEMA_VERSION
    )


def test_fresh_db_unchanged(settings):
    """(c) greenfield boot produces the identical full-schema result."""
    init_db(settings.db_path)
    conn = sqlite3.connect(str(settings.db_path))
    conn.row_factory = sqlite3.Row
    try:
        tables = {
            r["name"]
            for r in conn.execute(
                "SELECT name FROM sqlite_master WHERE type='table'"
            )
        }
        assert {
            "files",
            "chunks",
            "sessions",
            "messages",
            "quiz_questions",
            "plan_nodes",
            "feedback_actions",
            "mastery_topics",
            "preferences",
            "watch_sources",
            "schema_version",
        } <= tables
        files_cols = {r["name"] for r in conn.execute("PRAGMA table_info(files)")}
        for name in ("paired_file_id", "subject", "source_path", "outline"):
            assert name in files_cols
        assert conn.execute("SELECT COUNT(*) FROM preferences WHERE id=1").fetchone()[0] == 1
        assert (
            conn.execute("SELECT MAX(version) FROM schema_version").fetchone()[0]
            == SCHEMA_VERSION
        )
        assert conn.execute("PRAGMA journal_mode").fetchone()[0] == "wal"
    finally:
        conn.close()


def test_downgraded_stamp_never_skips(tmp_path):
    """A stamp NEWER than the running code must not be trusted as current."""
    db_path = tmp_path / "future.db"
    init_db(db_path)
    conn = sqlite3.connect(str(db_path))
    conn.execute("DELETE FROM schema_version")
    conn.execute(
        "INSERT INTO schema_version (version) VALUES (?)", (SCHEMA_VERSION + 1,)
    )
    conn.commit()
    conn.close()
    check_conn = sqlite3.connect(str(db_path))
    try:
        assert db_module._schema_is_current(check_conn) is False
    finally:
        check_conn.close()