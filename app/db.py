from __future__ import annotations

import sqlite3
from pathlib import Path
from typing import Iterator

from fastapi import Request

from app.config import Settings

# Bump whenever the schema below changes: _create_and_migrate skips its full
# sweep on DBs whose schema_version stamp already equals this value (PERF-08),
# so a stale stamp must never survive a schema edit. Bumping to 6 forces one
# final full sweep on DBs stamped by earlier versions (#40/#47 changed the
# schema without bumping). Bump to 7 adds generated_outputs.
SCHEMA_VERSION = 7

# fmt: off
_DDL = """
CREATE TABLE IF NOT EXISTS files (
    id            TEXT PRIMARY KEY,
    display_name  TEXT NOT NULL,
    storage_name  TEXT NOT NULL,
    mime_type     TEXT,
    size_bytes    INTEGER NOT NULL,
    sha256        TEXT NOT NULL,
    status        TEXT NOT NULL DEFAULT 'pending',
    warnings      TEXT NOT NULL DEFAULT '[]',
    error         TEXT,
    num_chunks    INTEGER NOT NULL DEFAULT 0,
    paired_file_id TEXT,
    subject       TEXT,
    source_path   TEXT,
    created_at    TEXT NOT NULL,
    updated_at    TEXT NOT NULL
);
CREATE UNIQUE INDEX IF NOT EXISTS idx_files_sha256 ON files (sha256);

CREATE TABLE IF NOT EXISTS chunks (
    id            TEXT PRIMARY KEY,
    file_id       TEXT NOT NULL REFERENCES files(id) ON DELETE CASCADE,
    chunk_index   INTEGER NOT NULL,
    text          TEXT NOT NULL,
    unicode_text  TEXT,
    environment   TEXT,
    label         TEXT,
    location_kind TEXT,
    page          INTEGER,
    slide         INTEGER,
    section       TEXT,
    start_line    INTEGER,
    end_line      INTEGER,
    char_start    INTEGER,
    char_end      INTEGER,
    UNIQUE (file_id, chunk_index)
);
CREATE INDEX IF NOT EXISTS idx_chunks_file ON chunks (file_id);

CREATE TABLE IF NOT EXISTS sessions (
    id                TEXT PRIMARY KEY,
    title             TEXT,
    goal              TEXT NOT NULL,
    phase             TEXT NOT NULL DEFAULT 'setup',
    grounding_mode    TEXT NOT NULL DEFAULT 'grounded',
    current_node_id   TEXT,
    nodes_since_check INTEGER NOT NULL DEFAULT 0,
    plan_json         TEXT,
    file_ids_json     TEXT NOT NULL DEFAULT '[]',
    created_at        TEXT NOT NULL,
    updated_at        TEXT NOT NULL
);

CREATE TABLE IF NOT EXISTS messages (
    id             TEXT PRIMARY KEY,
    session_id     TEXT NOT NULL REFERENCES sessions(id) ON DELETE CASCADE,
    client_msg_id  TEXT,
    role           TEXT NOT NULL,
    kind           TEXT NOT NULL DEFAULT 'text',
    content        TEXT NOT NULL,
    payload_json   TEXT,
    citations_json TEXT NOT NULL DEFAULT '[]',
    partial        INTEGER NOT NULL DEFAULT 0,
    created_at     TEXT NOT NULL
);
CREATE INDEX IF NOT EXISTS idx_messages_session ON messages (session_id, created_at);
CREATE INDEX IF NOT EXISTS idx_messages_client_msg ON messages (session_id, client_msg_id);

CREATE TABLE IF NOT EXISTS quiz_questions (
    id             TEXT PRIMARY KEY,
    session_id     TEXT NOT NULL REFERENCES sessions(id) ON DELETE CASCADE,
    kind           TEXT NOT NULL,
    topic          TEXT,
    difficulty     INTEGER,
    question       TEXT NOT NULL,
    options_json   TEXT NOT NULL,
    correct_index  INTEGER NOT NULL,
    explanation    TEXT,
    source_ref     TEXT,
    status         TEXT NOT NULL DEFAULT 'pending',
    user_choice    INTEGER,
    outcome        TEXT,
    confidence     TEXT,
    latency_ms     INTEGER,
    created_at     TEXT NOT NULL,
    answered_at    TEXT
);
CREATE INDEX IF NOT EXISTS idx_quiz_session ON quiz_questions (session_id);
CREATE INDEX IF NOT EXISTS idx_quiz_session_status ON quiz_questions (session_id, status);

CREATE TABLE IF NOT EXISTS plan_nodes (
    id             TEXT PRIMARY KEY,
    session_id     TEXT NOT NULL REFERENCES sessions(id) ON DELETE CASCADE,
    node_key       TEXT NOT NULL,
    title          TEXT NOT NULL,
    description    TEXT,
    depends_on_json TEXT NOT NULL DEFAULT '[]',
    status         TEXT NOT NULL DEFAULT 'pending',
    position       INTEGER NOT NULL,
    children_json  TEXT,
    UNIQUE (session_id, node_key)
);
CREATE INDEX IF NOT EXISTS idx_plan_session ON plan_nodes (session_id);

CREATE TABLE IF NOT EXISTS feedback_actions (
    id          TEXT PRIMARY KEY,
    session_id  TEXT NOT NULL REFERENCES sessions(id) ON DELETE CASCADE,
    question_id TEXT NOT NULL,
    action      TEXT NOT NULL,
    content     TEXT,
    created_at  TEXT NOT NULL
);
CREATE INDEX IF NOT EXISTS idx_feedback_session ON feedback_actions (session_id);

CREATE TABLE IF NOT EXISTS mastery_topics (
    session_id       TEXT NOT NULL DEFAULT '',
    topic            TEXT NOT NULL,
    label            TEXT NOT NULL,
    confidence       REAL NOT NULL DEFAULT 0,
    observed_count   INTEGER NOT NULL DEFAULT 0,
    correct_count    INTEGER NOT NULL DEFAULT 0,
    idk_count        INTEGER NOT NULL DEFAULT 0,
    overconfident_count INTEGER NOT NULL DEFAULT 0,
    underconfident_count INTEGER NOT NULL DEFAULT 0,
    last_assessed_at TEXT,
    evidence_json    TEXT NOT NULL DEFAULT '[]',
    notes            TEXT,
    PRIMARY KEY (session_id, topic)
);

CREATE TABLE IF NOT EXISTS review_cards (
    id              TEXT PRIMARY KEY,
    session_id      TEXT NOT NULL REFERENCES sessions(id) ON DELETE CASCADE,
    topic           TEXT NOT NULL,
    question_id     TEXT,
    kind            TEXT NOT NULL DEFAULT 'check',
    state           INTEGER NOT NULL DEFAULT 1,
    stability       REAL,
    difficulty      REAL,
    due             TEXT NOT NULL,
    last_review     TEXT,
    reps            INTEGER NOT NULL DEFAULT 0,
    lapses          INTEGER NOT NULL DEFAULT 0,
    card_json       TEXT NOT NULL,
    created_at      TEXT NOT NULL,
    updated_at      TEXT NOT NULL
);
CREATE INDEX IF NOT EXISTS idx_review_session ON review_cards (session_id);
CREATE INDEX IF NOT EXISTS idx_review_due ON review_cards (session_id, due);

CREATE TABLE IF NOT EXISTS preferences (
    id         INTEGER PRIMARY KEY CHECK (id = 1),
    depth      TEXT NOT NULL DEFAULT 'standard',
    pacing     TEXT NOT NULL DEFAULT 'normal',
    style      TEXT NOT NULL DEFAULT 'analogy-first',
    notes      TEXT,
    model      TEXT,
    num_ctx    INTEGER,
    lightweight INTEGER,
    thinking   INTEGER,
    updated_at TEXT NOT NULL
);

CREATE TABLE IF NOT EXISTS watch_sources (
    id            TEXT PRIMARY KEY,
    path          TEXT UNIQUE NOT NULL,
    enabled       INTEGER NOT NULL DEFAULT 1,
    last_scan_at  TEXT,
    last_error    TEXT,
    created_at    TEXT NOT NULL,
    updated_at    TEXT NOT NULL
);

CREATE TABLE IF NOT EXISTS generated_outputs (
    id           TEXT PRIMARY KEY,
    session_id   TEXT NOT NULL REFERENCES sessions(id) ON DELETE CASCADE,
    kind         TEXT NOT NULL,
    title        TEXT,
    payload_json TEXT NOT NULL,
    created_at   TEXT NOT NULL
);
CREATE INDEX IF NOT EXISTS idx_outputs_session_created
    ON generated_outputs (session_id, created_at);

CREATE TABLE IF NOT EXISTS schema_version (
    version INTEGER NOT NULL
);
"""
# fmt: on

# Columns added after the original DDL via idempotent ALTER TABLE.
_MIGRATED_COLUMNS = (
    ("files", "paired_file_id", "paired_file_id TEXT"),
    ("files", "subject", "subject TEXT"),
    ("files", "source_path", "source_path TEXT"),
    ("files", "outline", "outline TEXT"),
    # PERF-04: stat baseline for watch scans. The watcher skips read+hash when
    # both halves match; NULL (pre-migration rows) falls back to a full hash.
    ("files", "watch_mtime_ns", "watch_mtime_ns INTEGER"),
    ("files", "watch_size_bytes", "watch_size_bytes INTEGER"),
    ("chunks", "unicode_text", "unicode_text TEXT"),
    ("chunks", "environment", "environment TEXT"),
    ("chunks", "label", "label TEXT"),
    ("quiz_questions", "source_ref", "source_ref TEXT"),
    ("quiz_questions", "confidence", "confidence TEXT"),
    ("quiz_questions", "latency_ms", "latency_ms INTEGER"),
    ("mastery_topics", "overconfident_count", "overconfident_count INTEGER NOT NULL DEFAULT 0"),
    ("mastery_topics", "underconfident_count", "underconfident_count INTEGER NOT NULL DEFAULT 0"),
    ("preferences", "model", "model TEXT"),
    ("preferences", "num_ctx", "num_ctx INTEGER"),
    ("preferences", "lightweight", "lightweight INTEGER"),
    ("preferences", "thinking", "thinking INTEGER"),
)


def _ensure_column(conn: sqlite3.Connection, table: str, name: str, ddl: str) -> None:
    cols = {r[1] for r in conn.execute(f"PRAGMA table_info({table})")}
    if name not in cols:
        conn.execute(f"ALTER TABLE {table} ADD COLUMN {ddl}")


def _ensure_index(
    conn: sqlite3.Connection, name: str, table: str, cols_expr: str
) -> None:
    # Idempotent CREATE INDEX that degrades gracefully on ancient hand-built
    # databases carrying subset schemas: if any referenced column is absent we
    # skip the index rather than raising, so boot never regresses. Each term may
    # carry an optional ASC/DESC modifier; the base identifier is what we probe.
    present = {r[1] for r in conn.execute(f"PRAGMA table_info({table})")}
    terms = [t.strip() for t in cols_expr.split(",") if t.strip()]
    resolved: list[str] = []
    for term in terms:
        base = term.split()[0].strip()
        if base not in present:
            return
        resolved.append(term)
    conn.execute(
        f"CREATE INDEX IF NOT EXISTS {name} ON {table} ({', '.join(resolved)})"
    )


def init_db(db_path: Path, settings: Settings | None = None) -> None:
    _create_and_migrate(db_path)
    if settings is not None:
        _hydrate_settings_from_preferences(settings, db_path)


def _hydrate_settings_from_preferences(settings: Settings, db_path: Path) -> None:
    # the settings page persists model/ctx/lite/thinking in the preferences
    # table; load them into the live Settings so a container restart keeps
    # the web-ui model instead of crashing on the empty env MODEL
    conn = sqlite3.connect(str(db_path))
    conn.row_factory = sqlite3.Row
    try:
        row = conn.execute(
            "SELECT model, num_ctx, lightweight, thinking FROM preferences WHERE id = 1"
        ).fetchone()
    except sqlite3.OperationalError:
        return
    finally:
        conn.close()
    if row is None:
        return
    if row["model"]:
        settings.model = str(row["model"])
    if row["num_ctx"]:
        settings.ollama_num_ctx = int(row["num_ctx"])
    if row["lightweight"] is not None:
        settings.lightweight = bool(row["lightweight"])
    if row["thinking"] is not None:
        settings.ollama_thinking = bool(row["thinking"])


def _schema_is_current(conn: sqlite3.Connection) -> bool:
    """True when the DB already carries the current schema (PERF-08 stamp).

    Reads the ``schema_version`` stamp written by the last completed sweep.
    Any doubt — missing table, empty table, wrong version, query error —
    reports False so the caller runs the full sweep, which restamps on
    success. Because only a completed sweep writes the stamp, an interrupted
    migration leaves the old (or no) stamp and the next boot retries.
    """
    try:
        row = conn.execute("SELECT MAX(version) FROM schema_version").fetchone()
    except sqlite3.Error:
        return False
    return row is not None and row[0] == SCHEMA_VERSION


def _create_and_migrate(db_path: Path) -> None:
    db_path.parent.mkdir(parents=True, exist_ok=True)
    conn = sqlite3.connect(str(db_path))
    try:
        conn.execute("PRAGMA journal_mode=WAL")
        # PERF-08: every boot used to re-run the full DDL script, the column
        # and index probes, and the legacy quiz-latency backfill over the whole
        # table. Once a DB is stamped at SCHEMA_VERSION that work is pure
        # repetition, so skip it. Schema changes MUST bump SCHEMA_VERSION:
        # the bump invalidates older stamps and forces exactly one full sweep
        # (which picks up whatever the previous boots had deferred) before the
        # DB can take the fast path again.
        if _schema_is_current(conn):
            return
        _run_schema_sweep(conn)
    finally:
        conn.close()


def _run_schema_sweep(conn: sqlite3.Connection) -> None:
    """Full create/migrate pass; stamps SCHEMA_VERSION on completion.

    The whole sweep runs in one transaction and commits at the end, so a
    crash mid-migration leaves the old stamp untouched and the next boot
    retries instead of half-converging.
    """
    conn.executescript(_DDL)
    cols = {r[1] for r in conn.execute("PRAGMA table_info(sessions)")}
    if "nodes_since_check" not in cols:
        conn.execute(
            "ALTER TABLE sessions ADD COLUMN nodes_since_check INTEGER NOT NULL DEFAULT 0"
        )
    for table, name, ddl in _MIGRATED_COLUMNS:
        _ensure_column(conn, table, name, ddl)
    mastery_cols = {r[1] for r in conn.execute("PRAGMA table_info(mastery_topics)")}
    if "session_id" not in mastery_cols:
        conn.executescript(
            """
            ALTER TABLE mastery_topics RENAME TO mastery_topics_legacy;
            CREATE TABLE mastery_topics (
                session_id       TEXT NOT NULL DEFAULT '',
                topic            TEXT NOT NULL,
                label            TEXT NOT NULL,
                confidence       REAL NOT NULL DEFAULT 0,
                observed_count   INTEGER NOT NULL DEFAULT 0,
                correct_count    INTEGER NOT NULL DEFAULT 0,
                idk_count        INTEGER NOT NULL DEFAULT 0,
                overconfident_count INTEGER NOT NULL DEFAULT 0,
                underconfident_count INTEGER NOT NULL DEFAULT 0,
                last_assessed_at TEXT,
                evidence_json    TEXT NOT NULL DEFAULT '[]',
                notes            TEXT,
                PRIMARY KEY (session_id, topic)
            );
            INSERT INTO mastery_topics (session_id, topic, label, confidence,
                observed_count, correct_count, idk_count, overconfident_count,
                underconfident_count, last_assessed_at, evidence_json, notes)
            SELECT '', topic, label, confidence, observed_count, correct_count,
                idk_count, overconfident_count, underconfident_count,
                last_assessed_at, evidence_json, notes
            FROM mastery_topics_legacy;
            DROP TABLE mastery_topics_legacy;
            """
        )
    conn.execute(
        "UPDATE quiz_questions SET latency_ms = "
        "CAST(ROUND((julianday(answered_at) - julianday(created_at)) * 86400000) AS INTEGER) "
        "WHERE latency_ms IS NULL AND created_at IS NOT NULL AND answered_at IS NOT NULL"
    )
    conn.execute("CREATE INDEX IF NOT EXISTS idx_files_status ON files (status)")
    conn.execute("CREATE INDEX IF NOT EXISTS idx_files_subject ON files (subject)")
    conn.execute(
        "CREATE INDEX IF NOT EXISTS idx_files_source_path ON files (source_path)"
    )
    # PERF-06: kill the remaining TEMP B-TREE plans measured by EXPLAIN
    # QUERY PLAN on a prod-schema-scale DB (each verified before/after):
    #   sessions ORDER BY updated_at      -> SCAN + TEMP B-TREE removed
    #   pending quiz ORDER BY created_at  -> TEMP B-TREE removed
    #   due cards ORDER BY due, reps      -> TEMP B-TREE removed
    #   review GROUP BY topic             -> TEMP B-TREE removed
    # Guarded like _ensure_column: ancient hand-built databases may carry
    # subset schemas without these columns, and boot must never regress.
    _ensure_index(
        conn, "idx_sessions_updated", "sessions", "updated_at DESC"
    )
    _ensure_index(
        conn,
        "idx_quiz_session_status_created",
        "quiz_questions",
        "session_id, status, created_at",
    )
    _ensure_index(
        conn, "idx_review_session_due_reps", "review_cards", "session_id, due, reps"
    )
    _ensure_index(
        conn, "idx_review_session_topic", "review_cards", "session_id, topic"
    )
    conn.execute("DELETE FROM schema_version")
    conn.execute(
        "INSERT INTO schema_version (version) VALUES (?)", (SCHEMA_VERSION,)
    )
    conn.execute(
        "INSERT OR IGNORE INTO preferences (id, updated_at) VALUES (1, '')"
    )
    conn.commit()


def open_db(db_path: Path) -> sqlite3.Connection:
    conn = sqlite3.connect(str(db_path), check_same_thread=False)
    conn.row_factory = sqlite3.Row
    conn.execute("PRAGMA foreign_keys=ON")
    conn.execute("PRAGMA busy_timeout=5000")
    return conn


def get_conn(request: Request) -> Iterator[sqlite3.Connection]:
    conn = open_db(request.app.state.settings.db_path)
    try:
        yield conn
    finally:
        conn.close()


def rows_to_dicts(cursor: sqlite3.Cursor) -> list[dict]:
    return [dict(row) for row in cursor.fetchall()]


def row_to_dict(row: sqlite3.Row | None) -> dict | None:
    return dict(row) if row is not None else None
