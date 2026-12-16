"""PERF-09 regression tests: list_sessions limit pushdown.

Contract pinned here (auditor-measured findings, manager-commissioned batch):

* ``SessionService.list(limit=...)`` applies the cap IN SQL -- SQLite stops at
  the ``idx_sessions_updated`` boundary instead of materializing every session
  row and slicing in Python.
* Row-count and ordering identity at synthetic scale: ``list(limit=k)`` must
  equal the prefix of the unbounded listing for every k, ties included.
* Wire-shape identity: ``GET /api/sessions?limit=k`` returns the same JSON
  items as the unbounded endpoint (byte-comparable element-wise), including
  the historical edge-case semantics (limit<=0 or absent == no cap).
* Existing consumers keep working unchanged: bulk-delete relies on the
  UNBOUNDED listing; the static sessions page fetches with no param.
"""

from __future__ import annotations

import sqlite3
from datetime import datetime, timedelta, timezone

import pytest

from app.services.sessions import SessionService

# Synthetic scale: far past any realistic UI need, small enough to stay fast.
N_SESSIONS = 2_000
TIE_EVERY = 20  # every 20th row reuses the previous timestamp (tie stress)


def _iso(dt: datetime) -> str:
    return dt.isoformat(timespec="milliseconds").replace("+00:00", "Z")


@pytest.fixture
def seeded_conn(conn: sqlite3.Connection) -> sqlite3.Connection:
    """Seed N_SESSIONS rows with (mostly) distinct, tie-containing timestamps."""
    base = datetime(2026, 1, 1, tzinfo=timezone.utc)
    rows = []
    prev_ts: str | None = None
    for i in range(N_SESSIONS):
        ts = _iso(base - timedelta(seconds=i))
        if i % TIE_EVERY == 0 and i > 0 and prev_ts is not None:
            ts = prev_ts  # force a duplicate-timestamp group
        prev_ts = ts
        rows.append(
            (
                f"s{i:05d}",
                f"title {i}",
                f"goal {i}",
                "[]",
                _iso(base - timedelta(days=30)),
                ts,
            )
        )
    conn.executemany(
        "INSERT INTO sessions (id, title, goal, file_ids_json, created_at,"
        " updated_at) VALUES (?, ?, ?, ?, ?, ?)",
        rows,
    )
    conn.commit()
    return conn


def _dump(sessions) -> list[dict]:
    return [s.model_dump() for s in sessions]


def test_list_limit_pushdown_reaches_sql(seeded_conn, settings):
    """The cap must appear in the executed SQL, not be a Python post-filter."""
    service = SessionService(seeded_conn, settings)
    limited_stmts: list[str] = []
    unbounded_stmts: list[str] = []
    seeded_conn.set_trace_callback(limited_stmts.append)
    try:
        limited = service.list(limit=25)
        seeded_conn.set_trace_callback(unbounded_stmts.append)
        unbounded = service.list()
    finally:
        seeded_conn.set_trace_callback(None)

    assert limited and len(limited) == 25
    assert len(unbounded) == N_SESSIONS
    # NOTE: compare against the UPPERCASED needle -- s.upper() is all caps.
    limited_selects = [s for s in limited_stmts if "FROM SESSIONS" in s.upper()]
    unbounded_selects = [s for s in unbounded_stmts if "FROM SESSIONS" in s.upper()]
    assert limited_selects, "no sessions SELECT traced for the limited call"
    assert any("LIMIT" in s.upper() for s in limited_selects), (
        f"no LIMIT clause in executed SQL: {limited_selects}"
    )
    assert not any(
        "LIMIT" in s.upper() for s in unbounded_selects
    ), "unbounded listing must not emit a LIMIT"
    # The pushdown must ride the #47 index, not sort the whole table: with
    # idx_sessions_updated present, SQLite SEARCHes the index instead of
    # SCANning + TEMP B-TREE for the ORDER BY ... DESC.
    plan = seeded_conn.execute(
        "EXPLAIN QUERY PLAN SELECT * FROM sessions "
        "ORDER BY updated_at DESC LIMIT ?",
        (25,),
    ).fetchall()
    plan_text = " ".join(str(tuple(r)) for r in plan).upper()
    assert "IDX_SESSIONS_UPDATED" in plan_text, plan_text
    assert "TEMP B-TREE" not in plan_text, plan_text


def test_list_limit_row_count_identity_at_scale(seeded_conn, settings):
    """list(limit=k) == unbounded[:k] for every k, byte-for-byte at model level."""
    service = SessionService(seeded_conn, settings)
    unbounded = _dump(service.list())
    assert len(unbounded) == N_SESSIONS
    # sanity: strictly non-increasing updated_at (index order)
    stamps = [s["updated_at"] for s in unbounded]
    assert stamps == sorted(stamps, reverse=True)
    for k in (1, 3, 25, 249, 1_000, N_SESSIONS - 1, N_SESSIONS, N_SESSIONS + 5_000):
        limited = _dump(service.list(limit=k))
        assert limited == unbounded[:k], f"prefix mismatch at limit={k}"


def test_list_limit_edge_values_keep_history_semantics(seeded_conn, settings):
    """Old endpoint guard was `if limit is not None and limit > 0`; keep it."""
    service = SessionService(seeded_conn, settings)
    unbounded = _dump(service.list())
    assert _dump(service.list(limit=None)) == unbounded
    assert _dump(service.list(limit=0)) == unbounded
    assert _dump(service.list(limit=-5)) == unbounded


def test_endpoint_wire_shape_identical_with_limit(client, seeded_conn, settings):
    """GET /api/sessions?limit=k serves the SAME JSON items as the full list."""
    full = client.get("/api/sessions")
    assert full.status_code == 200
    full_items = full.json()
    assert len(full_items) == N_SESSIONS
    for k in (1, 7, 500):
        limited = client.get(f"/api/sessions", params={"limit": k})
        assert limited.status_code == 200
        items = limited.json()
        assert len(items) == k
        assert items == full_items[:k]
        # per-item wire identity: identical key sets and serialized payloads
        for got, want in zip(items, full_items[:k]):
            assert set(got.keys()) == set(want.keys())
            assert got == want
    # edge semantics survive the HTTP layer too
    assert len(client.get("/api/sessions", params={"limit": 0}).json()) == N_SESSIONS
    assert len(client.get("/api/sessions", params={"limit": -1}).json()) == N_SESSIONS


def test_bulk_delete_consumer_still_sees_unbounded_listing(
    client, seeded_conn, settings, override_llm
):
    """bulk-delete enumerates ALL sessions (no limit) to compute the delete set."""
    kept = [r["id"] for r in seeded_conn.execute(
        "SELECT id FROM sessions ORDER BY updated_at DESC LIMIT 2"
    ).fetchall()]
    resp = client.post("/api/sessions/bulk-delete", json={"keep": kept})
    assert resp.status_code == 200
    assert resp.json() == {"deleted": N_SESSIONS - len(kept)}
    remaining = client.get("/api/sessions").json()
    assert [s["id"] for s in remaining] == kept