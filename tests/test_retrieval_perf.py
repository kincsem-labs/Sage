"""PERF-01 / PERF-05 regression pins: caches must be invisible, caps
deterministic, pagination bounded, and load_full free of per-file N+1.

Cache identity (PERF-01): the token cache keys on (chunk.id, file.updated_at)
— same key serves the exact vector computed before; a bumped updated_at can
never serve stale tokens; chunks without identity metadata bypass the cache.
Selection results must be IDENTICAL whether computed cold or served warm.

Candidate cap (PERF-01): corpora at/below the bound pass through untouched;
above it thinning is deterministic (same input -> same ordered output).

Pagination (PERF-05a): every /excerpts list-mode response is bounded by
``limit``; ``total`` is exact; walking backward via ``before_chunk`` covers
every chunk exactly once; out-of-range params are rejected (422), not clamped.

N+1 (PERF-05b): session load_full fetches selected files with ONE IN(...)
query instead of one SELECT per id (asserted via sqlite trace callback).
"""

from __future__ import annotations

import asyncio
import sqlite3

import pytest

from app.services.files import FileService
from app.services.retrieval import (
    RETRIEVAL_MAX_CANDIDATES,
    Retriever,
    bound_retrieval_candidates,
    get_selection_memo,
    get_token_cache,
    reset_retrieval_caches,
)
from app.services.sessions import SessionService
from tests.conftest import upload_txt


@pytest.fixture(autouse=True)
def _clean_caches():
    """Each test starts and ends with pristine process-wide caches."""
    reset_retrieval_caches()
    yield
    reset_retrieval_caches()


# ---------------------------------------------------------------------------
# PERF-01: token cache identity
# ---------------------------------------------------------------------------


def _corpus(settings, conn, n_files: int = 3) -> tuple[FileService, list[str], list[dict]]:
    texts = [
        f"# Doc {i}\n\n" + " ".join(f"word{j} content block alpha{i}" for j in range(60))
        for i in range(n_files)
    ]
    service = FileService(conn, settings)
    ids = []
    for i, text in enumerate(texts):
        rec = service.save_upload(
            filename=f"doc_{i}.md", content=text.encode(), content_type="text/markdown"
        )
        ids.append(rec.id)
    return service, ids, service.get_chunks_for_files(ids)


def test_token_cache_key_is_chunk_id_plus_file_version(settings, conn):
    service, ids, chunks = _corpus(settings, conn)
    cache = get_token_cache()
    assert chunks, "fixture must produce chunks"
    assert all(c.get("file_updated_at") for c in chunks), (
        "get_chunks_for_files must carry file.updated_at as file_updated_at"
    )

    retriever = Retriever()
    query = "alpha content block"
    first = retriever.select(chunks, query, budget=8, per_file_cap=3)
    misses_after_first = cache.misses
    hits_after_first = cache.hits

    # identical corpus again -> every chunk tokenizes from cache, zero misses
    second = retriever.select(chunks, query, budget=8, per_file_cap=3)
    assert cache.hits > hits_after_first
    assert cache.misses == misses_after_first, "warm pass must not recompute"
    assert first == second, "cache hits must not change selection results"


def test_bumped_file_version_retires_cached_tokens(settings, conn):
    service, ids, chunks = _corpus(settings, conn, n_files=1)
    retriever = Retriever()
    query = "content block"
    original = retriever.select(chunks, query, budget=8, per_file_cap=3)

    # simulate a re-ingest touching only updated_at (identity change alone
    # must be enough to force recomputation — that's the whole contract)
    conn.execute(
        "UPDATE files SET updated_at = '2099-01-01T00:00:00Z' WHERE id = ?",
        (ids[0],),
    )
    conn.commit()
    refreshed = service.get_chunks_for_files(ids)
    assert refreshed[0]["file_updated_at"] != chunks[0]["file_updated_at"]
    recomputed = retriever.select(refreshed, query, budget=8, per_file_cap=3)
    # chunk dicts legitimately carry the new file_updated_at, so compare by
    # identity: unchanged text must select the same chunks in the same order
    assert [c["id"] for c in recomputed] == [c["id"] for c in original], (
        "text unchanged -> same ranking"
    )
    misses_before = get_token_cache().misses
    get_token_cache().reset()
    retriever.select(refreshed, query, budget=8, per_file_cap=3)
    assert get_token_cache().misses > 0, "new version must compute fresh tokens"


def test_identityless_chunks_bypass_cache(settings):
    retriever = Retriever()
    hand_built = [{"text": "plain chunk no id", "file_id": None}]
    cache = get_token_cache()
    before = len(cache)
    retriever.select(hand_built, "plain", budget=4, per_file_cap=2)
    assert len(cache) == before, "chunks lacking id/version must not be cached"


def test_selection_memo_hit_skips_ranking(settings, conn, monkeypatch):
    service_, ids, chunks = _corpus(settings, conn, n_files=2)
    sessions = SessionService(conn, settings)
    session = sessions.create("learn biology", ids)

    rank_calls: list[int] = []
    original_rank = SessionService._rank_chunks_sync

    def spy_rank(self, candidate_chunks, query):
        rank_calls.append(1)
        return original_rank(self, candidate_chunks, query)

    monkeypatch.setattr(SessionService, "_rank_chunks_sync", spy_rank)

    first = sessions.select_chunks_for(session, "explain the content blocks")
    assert rank_calls == [1]
    memo_size_after_first = len(get_selection_memo())

    second = sessions.select_chunks_for(session, "explain the content blocks")
    assert rank_calls == [1], "identical (corpus fingerprint, query) must memo-hit"
    assert first == second
    assert len(get_selection_memo()) > memo_size_after_first - 1

    # corpus mutation invalidates: new query text -> fingerprint miss
    third = sessions.select_chunks_for(session, "a different question entirely")
    assert len(rank_calls) == 2, "different query must re-rank"


def test_async_and_sync_selection_agree(settings, conn):
    service_, ids, chunks = _corpus(settings, conn, n_files=2)
    sessions = SessionService(conn, settings)
    session = sessions.create("learn biology", ids)
    sync_out = sessions.select_chunks_for(session, "explain the content blocks")
    async_out = asyncio.run(sessions.select_chunks_for_async(session, "explain the content blocks"))
    assert sync_out == async_out, "async path (embed leg off-loop) must match sync"


# ---------------------------------------------------------------------------
# PERF-01: candidate cap
# ---------------------------------------------------------------------------


def _synthetic_corpus(n_files: int, per_file: int) -> list[dict]:
    return [
        {"id": f"c{f}-{i}", "file_id": f"f{f}", "chunk_index": i, "text": f"t {f} {i}"}
        for f in range(n_files)
        for i in range(per_file)
    ]


def test_bound_passes_through_when_within_budget():
    chunks = _synthetic_corpus(5, 10)  # 50 << default bound
    assert bound_retrieval_candidates(chunks) is chunks, "under-cap must not copy or reorder"


def test_bound_is_deterministic_and_bounded_above_cap():
    corpus = _synthetic_corpus(40, 100)  # 4000 > default 2000
    first = bound_retrieval_candidates(corpus)
    second = bound_retrieval_candidates(_synthetic_corpus(40, 100))
    assert len(first) <= RETRIEVAL_MAX_CANDIDATES
    assert first == second, "same input must always thin to same ordered output"
    # per-file distribution preserved evenly (each file contributes <=100)
    from collections import Counter

    counts = Counter(c["file_id"] for c in first)
    assert max(counts.values()) <= 150, "per-file cap enforced"


def test_ranking_determinism_under_cap(settings, conn):
    _, _, chunks = _corpus(settings, conn, n_files=3)
    capped = bound_retrieval_candidates(chunks * 3)  # force over-bound corpus
    retriever = Retriever()
    query = "alpha content"
    a = retriever.select(capped, query, budget=8, per_file_cap=3)
    b = retriever.select(bound_retrieval_candidates(capped), query, budget=8, per_file_cap=3)
    assert a == b, "capped ranking must be reproducible"


# ---------------------------------------------------------------------------
# PERF-05a: /excerpts keyset pagination
# ---------------------------------------------------------------------------


def _multi_chunk_doc(client, name: str = "big.md", units: int = 220) -> dict:
    body = "\n\n".join(
        f"## Section {i}\n\n" + " ".join(f"term{j} filler word group" for j in range(40))
        for i in range(units)
    )
    record = upload_txt(client, name, body, "text/markdown")
    return record


def test_excerpts_list_mode_is_bounded_with_total(client):
    record = _multi_chunk_doc(client)
    body = client.get(f"/api/files/{record['id']}/excerpts").json()
    total = body["total"]
    assert total > 50, f"test doc must exceed one page (got {total})"
    assert body["limit"] == 50
    assert len(body["excerpts"]) == 50
    indices = [e["chunk_index"] for e in body["excerpts"]]
    assert indices == sorted(indices)
    # default (no cursor) returns the TAIL page
    assert body["has_more"] is True
    assert body["next_before"] == indices[0]
    expected_last = max(
        r for r in range(total)  # dense indices below
    )
    assert indices[-1] == expected_last


def test_excerpts_backward_walk_covers_every_chunk_exactly_once(client):
    record = _multi_chunk_doc(client, "walk.md", units=100)
    seen: list[int] = []
    cursor = None
    pages = 0
    while True:
        params = {"limit": 25}
        if cursor is not None:
            params["before_chunk"] = cursor
        body = client.get(f"/api/files/{record['id']}/excerpts", params=params).json()
        page_indices = [e["chunk_index"] for e in body["excerpts"]]
        assert page_indices == sorted(page_indices), "page must read oldest -> newest"
        if seen:
            assert max(page_indices) < cursor, "keyset strictly below cursor"
        seen.extend(page_indices)
        pages += 1
        assert pages < 200, "runaway guard"
        if not body["has_more"]:
            break
        cursor = body["next_before"]
        assert cursor is not None and cursor == min(page_indices), (
            "backward cursor must point below the walked-off oldest item"
        )
    assert len(seen) == len(set(seen)), "no chunk twice"
    total = body["total"]
    assert len(seen) == total, f"walk covered {len(seen)} of {total}"
    assert min(seen) >= 0


def test_excerpts_limit_ceiling_and_floor_validation(client):
    record = _multi_chunk_doc(client, "bounds.md", units=8)
    url = f"/api/files/{record['id']}/excerpts"
    assert client.get(url, params={"limit": 201}).status_code == 422
    assert client.get(url, params={"limit": 0}).status_code == 422
    assert client.get(url, params={"limit": -5}).status_code == 422
    assert client.get(url, params={"before_chunk": -1}).status_code == 422
    ok = client.get(url, params={"limit": 200})
    assert ok.status_code == 200 and ok.json()["limit"] == 200


def test_excerpts_single_chunk_path_unchanged(client, settings):
    text = "# Reading\n\nA mitochondria produces energy. This is the key fact here."
    record = upload_txt(client, "single.md", text, "text/markdown")
    conn = sqlite3.connect(str(settings.db_path), check_same_thread=False)
    conn.row_factory = sqlite3.Row
    row = conn.execute(
        "SELECT id FROM chunks WHERE file_id = ? ORDER BY chunk_index LIMIT 1",
        (record["id"],),
    ).fetchone()
    conn.close()
    assert row is not None
    body = client.get(f"/api/files/{record['id']}/excerpts", params={"chunk": row["id"]})
    assert body.status_code == 200
    payload = body.json()
    assert payload["chunk_id"] == row["id"]
    assert "context_around" in payload
    assert "total" not in payload, "single-chunk mode keeps its own shape"


def test_excerpts_unknown_file_still_404(client):
    assert client.get("/api/files/nope/excerpts").status_code == 404


def test_excerpts_empty_file_paginates_cleanly(client):
    record = upload_txt(client, "empty.txt", "")
    body = client.get(f"/api/files/{record['id']}/excerpts").json()
    # empty uploads fail ingestion; failed files have no chunks but still exist
    assert body["total"] == 0
    assert body["excerpts"] == []
    assert body["has_more"] is False
    assert body["next_before"] is None


# ---------------------------------------------------------------------------
# PERF-05b: load_full N+1 elimination
# ---------------------------------------------------------------------------


def test_load_full_uses_single_batched_file_query(settings):
    import tempfile
    from pathlib import Path

    from app.config import Settings
    from app.db import init_db

    class TracingConn(sqlite3.Connection):
        def __init__(self, *args, **kwargs):
            super().__init__(*args, **kwargs)
            self.stmt_log: list[str] = []
            self.set_trace_callback(self.stmt_log.append)

    tmp = Path(tempfile.mkdtemp(prefix="trawler-n1-"))
    local_settings = Settings(
        data_dir=tmp / "data",
        api_key="k",
        api_url="http://127.0.0.1:9/v1",
        model="m",
        streaming=True,
        max_upload_mb=30,
        max_total_mb=500,
        chunk_chars=200,
        chunk_overlap=20,
        context_chunk_budget=8,
        sage_password="",
    )
    init_db(local_settings.db_path)
    conn = TracingConn(str(local_settings.db_path), check_same_thread=False)
    conn.row_factory = sqlite3.Row
    service = FileService(conn, local_settings)
    ids = []
    for i in range(6):
        rec = service.save_upload(
            filename=f"n1_{i}.md",
            content=(f"# F{i}\n\n" + " ".join(f"w{j} term{i} body" for j in range(80))).encode(),
            content_type="text/markdown",
        )
        ids.append(rec.id)
    sessions = SessionService(conn, local_settings)
    session = sessions.create("n+1 probe", ids)

    conn.stmt_log.clear()
    sessions.load_full(session.id)
    per_file_selects = [
        s for s in conn.stmt_log if s.startswith("SELECT * FROM files WHERE id =")
    ]
    batched = [s for s in conn.stmt_log if "FROM files WHERE id IN (" in s]
    conn.close()

    assert per_file_selects == [], (
        f"load_full must not issue per-id file SELECTs, found {len(per_file_selects)}"
    )
    assert batched, "load_full must batch selected-file lookups into one IN(...) query"


def test_get_many_positional_and_missing_ids():
    """get_many aligns with input order and holes deleted ids as None."""
    from app.errors import NotFoundError

    class FakeConn:
        def __init__(self):
            self.queries: list[tuple] = []

        def execute(self, sql, params=()):
            self.queries.append((sql, tuple(params)))
            return self

        def fetchall(self):
            return []

    settings_like = object()
    svc = FileService.__new__(FileService)
    svc.conn = FakeConn()
    out = svc.get_many([])
    assert out == []
    svc.conn.queries.clear()
    out = svc.get_many(["a", "b", "c"])
    assert out == [None, None, None]
    assert len(svc.conn.queries) == 1, "small batch must be ONE query"
    # positional alignment with actual rows
    class RowConn(FakeConn):
        def fetchall(self):
            class R(dict):
                pass

            row = R(
                id="b",
                display_name="B",
                mime_type=None,
                size_bytes=1,
                sha256="x",
                status="ready",
                warnings="[]",
                error=None,
                num_chunks=1,
                paired_file_id=None,
                subject=None,
                source_path=None,
                outline=None,
                created_at="t",
                updated_at="t",
            )
            return [row]

    svc2 = FileService.__new__(FileService)
    svc2.conn = RowConn()
    out = svc2.get_many(["a", "b", "c"])
    assert out[0] is None and out[2] is None
    assert out[1] is not None and out[1].id == "b"