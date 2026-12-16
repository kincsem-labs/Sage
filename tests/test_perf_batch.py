from __future__ import annotations

"""regression pins for SAGE-PERF-01 (retrieval caches) + SAGE-PERF-05 (bounded endpoints)."""

import pytest

from app.services.files import FileService
from app.services.retrieval import (
    Retriever,
    retrieval_cache_stats,
    reset_retrieval_caches,
)
from app.services.sessions import SessionService


def _chunk(chunk_id: str, file_id: str, text: str, chunk_index: int) -> dict:
    return {
        "id": chunk_id,
        "file_id": file_id,
        "text": text,
        "unicode_text": None,
        "section": "",
        "chunk_index": chunk_index,
    }


def _corpus() -> list[dict]:
    return [
        _chunk("c0", "f1", "cell division cytokinesis biology review notes", 0),
        _chunk("c1", "f1", "quantum physics entanglement photon experiments", 1),
        _chunk("c2", "f2", "the quick brown fox jumps over the lazy dog", 0),
        _chunk("c3", "f2", "mitochondrial dna genome replication enzymes", 1),
    ]

def _msg_ids(payload: dict) -> list[str]:
    """Message ids from load_full output; entries are Message models at the
    service layer and plain dicts after JSON serialization."""
    return [m["id"] if isinstance(m, dict) else m.id for m in payload["messages"]]


class TestRetrievalCaching:
    def test_repeat_select_hits_rank_cache_without_retokenizing(self):
        retriever = Retriever()
        corpus = _corpus()
        first = retriever.select(corpus, "cytokinesis division", budget=4, per_file_cap=4)
        stats_after_first = retrieval_cache_stats()
        assert stats_after_first["token_misses"] >= len(corpus)
        assert stats_after_first["rank_misses"] == 1

        second = retriever.select(corpus, "cytokinesis division", budget=4, per_file_cap=4)
        stats_after_second = retrieval_cache_stats()
        # identical (corpus, query) serves straight from the rank cache:
        # neither tokenization nor scoring is recomputed
        assert stats_after_second["rank_hits"] == 1
        assert stats_after_second["token_hits"] == stats_after_first["token_hits"]
        assert second == first

    def test_new_query_reuses_cached_chunk_tokens(self):
        retriever = Retriever()
        corpus = _corpus()
        retriever.select(corpus, "cytokinesis division", budget=4, per_file_cap=4)
        misses_before = retrieval_cache_stats()["token_misses"]
        retriever.select(corpus, "entanglement photon", budget=4, per_file_cap=4)
        stats = retrieval_cache_stats()
        assert stats["token_misses"] == misses_before
        assert stats["token_hits"] >= len(corpus)

    def test_warm_and_cold_runs_agree(self):
        corpus = _corpus()
        cold = Retriever().select(corpus, "dna genome", budget=3, per_file_cap=2)
        reset_retrieval_caches()
        warm = Retriever().select(corpus, "dna genome", budget=3, per_file_cap=2)
        assert warm == cold
        assert warm

    def test_empty_query_rank_order_is_stable_and_cached(self):
        corpus = _corpus()
        retriever = Retriever()
        first_ids = [c["id"] for c in retriever.select(corpus, "", budget=2)]
        assert first_ids == ["c0", "c1"]
        again = [c["id"] for c in retriever.select(corpus, "", budget=2)]
        assert again == first_ids
        assert retrieval_cache_stats()["rank_hits"] == 1

    def test_same_id_with_edited_text_reresolves(self):
        # a recycled chunk id must never serve stale tokens: entries carry
        # their source text and re-verify equality on every hit
        corpus = _corpus()
        retriever = Retriever()
        assert retriever.select(corpus, "cytokinesis", budget=1)[0]["id"] == "c0"
        assert retriever.select(corpus, "chlorophyll glucose", budget=1) == []
        corpus[2]["text"] = "chlorophyll glucose light reaction thylakoid membrane stack"
        top = retriever.select(corpus, "chlorophyll glucose", budget=1)
        assert top[0]["id"] == "c2"

    def test_changed_corpus_invalidates_rank_cache(self):
        corpus = _corpus()
        retriever = Retriever()
        before = [c["id"] for c in retriever.select(corpus, "cytokinesis", budget=4, per_file_cap=4)]
        assert before == ["c0"]
        corpus[1]["text"] = "review notes on cell division cytokinesis stages"
        after = [c["id"] for c in retriever.select(corpus, "cytokinesis", budget=4, per_file_cap=4)]
        assert after == ["c0", "c1"]

    def test_distinct_queries_get_distinct_rank_entries(self):
        corpus = _corpus()
        retriever = Retriever()
        retriever.select(corpus, "cytokinesis", budget=4, per_file_cap=4)
        retriever.select(corpus, "entanglement photon", budget=4, per_file_cap=4)
        stats = retrieval_cache_stats()
        assert stats["rank_misses"] == 2
        assert stats["rank_hits"] == 0

    def test_budget_and_cap_applied_after_caching(self):
        corpus = _corpus()
        retriever = Retriever()
        wide = retriever.select(corpus, "", budget=10, per_file_cap=10)
        assert wide == corpus
        narrowed = retriever.select(corpus, "", budget=2, per_file_cap=1)
        assert [c["id"] for c in narrowed] == ["c0", "c2"]

    def test_reset_clears_stats_and_entries(self):
        Retriever().select(_corpus(), "division", budget=4, per_file_cap=4)
        reset_retrieval_caches()
        stats = retrieval_cache_stats()
        assert stats == {
            "token_hits": 0,
            "token_misses": 0,
            "rank_hits": 0,
            "rank_misses": 0,
        }


class TestBoundedExcerpts:
    def _file_with_chunks(self, conn, count: int) -> str:
        file_id = "perf-doc-1"
        conn.execute(
            """
            INSERT INTO files (id, display_name, storage_name, mime_type,
                               size_bytes, sha256, status, warnings, num_chunks,
                               created_at, updated_at)
            VALUES (?, 'doc.md', 'doc.md', 'text/markdown', 100, ?, 'ready',
                    '[]', ?, '2026-12-16T00:00:00.000Z', '2026-12-16T00:00:00.000Z')
            """,
            (file_id, f"sha-{file_id}", count),
        )
        for i in range(count):
            conn.execute(
                "INSERT INTO chunks (id, file_id, chunk_index, text) VALUES (?, ?, ?, ?)",
                (f"cx{i}", file_id, i, f"chunk body {i}"),
            )
        conn.commit()
        return file_id

    def test_list_mode_defaults_respect_page_size_and_report_total(self, client, conn):
        file_id = self._file_with_chunks(conn, 5)
        body = client.get(f"/api/files/{file_id}/excerpts").json()
        assert body["total"] == 5
        assert body["limit"] == 500
        assert body["offset"] == 0
        assert [e["chunk_index"] for e in body["excerpts"]] == [0, 1, 2, 3, 4]

    def test_limit_and_offset_page_through(self, client, conn):
        file_id = self._file_with_chunks(conn, 5)
        page = client.get(
            f"/api/files/{file_id}/excerpts", params={"limit": 2, "offset": 3}
        ).json()
        assert [e["chunk_index"] for e in page["excerpts"]] == [3, 4]
        assert page["total"] == 5
        tail = client.get(
            f"/api/files/{file_id}/excerpts", params={"limit": 2, "offset": 10}
        ).json()
        assert tail["excerpts"] == []
        assert tail["total"] == 5

    def test_explicit_large_limit_is_hard_capped(self, client, conn):
        file_id = self._file_with_chunks(conn, 2)
        assert client.get(
            f"/api/files/{file_id}/excerpts", params={"limit": 5001}
        ).status_code == 422

    def test_out_of_range_params_rejected(self, client, conn):
        file_id = self._file_with_chunks(conn, 2)
        assert client.get(
            f"/api/files/{file_id}/excerpts", params={"limit": 0}
        ).status_code == 422
        assert client.get(
            f"/api/files/{file_id}/excerpts", params={"offset": -1}
        ).status_code == 422

    def test_unknown_file_still_404(self, client):
        assert client.get("/api/files/nope/excerpts").status_code == 404

    def test_chunk_mode_unaffected_by_bounds(self, client, conn):
        file_id = self._file_with_chunks(conn, 3)
        body = client.get(
            f"/api/files/{file_id}/excerpts", params={"chunk": "cx1"}
        ).json()
        assert body["chunk_id"] == "cx1"
        assert body["context_around"]["before"] == "chunk body 0"
        assert body["context_around"]["after"] == "chunk body 2"


class TestSessionLoadBounds:
    def _session_with_messages(self, conn, settings, count: int):
        sessions = SessionService(conn, settings)
        session = sessions.create(goal="learn fractions", file_ids=[])
        for i in range(count):
            conn.execute(
                "INSERT INTO messages (id, session_id, role, kind, content, partial, created_at)"
                " VALUES (?, ?, 'user', 'text', ?, 0, ?)",
                (f"m{i}", session.id, f"message {i}", f"2026-12-16T00:00:{i:02d}.000Z"),
            )
        conn.commit()
        return sessions, session

    def test_default_payload_is_complete_and_reports_total(self, conn, settings):
        sessions, session = self._session_with_messages(conn, settings, 4)
        full = sessions.load_full(session.id)
        assert len(full["messages"]) == 4
        assert full["messages_total"] == 4
        assert _msg_ids(full) == ["m0", "m1", "m2", "m3"]

    def test_limit_returns_most_recent_window_in_order(self, conn, settings):
        sessions, session = self._session_with_messages(conn, settings, 4)
        bounded = sessions.load_full(session.id, limit=2)
        assert _msg_ids(bounded) == ["m2", "m3"]
        assert bounded["messages_total"] == 4
        assert bounded["plan"] == [] and bounded["quiz"] == []

    def test_since_cursor_returns_only_later_messages(self, conn, settings):
        sessions, session = self._session_with_messages(conn, settings, 4)
        delta = sessions.load_full(session.id, since="m1")
        assert _msg_ids(delta) == ["m2", "m3"]
        combo = sessions.load_full(session.id, since="m0", limit=1)
        # limit bounds to the most recent window after the cursor
        assert _msg_ids(combo) == ["m3"]

    def test_since_tie_breaks_on_rowid_not_timestamp_alone(self, conn, settings):
        sessions = SessionService(conn, settings)
        session = sessions.create(goal="tie test", file_ids=[])
        same_ts = "2026-12-16T00:00:00.000Z"
        for msg_id in ("t0", "t1", "t2"):
            conn.execute(
                "INSERT INTO messages (id, session_id, role, kind, content, partial, created_at)"
                " VALUES (?, ?, 'user', 'text', 'x', 0, ?)",
                (msg_id, session.id, same_ts),
            )
        conn.commit()
        delta = sessions.load_full(session.id, since="t1")
        assert _msg_ids(delta) == ["t2"]

    def test_partial_markers_stay_hidden_under_bounds(self, conn, settings):
        sessions, session = self._session_with_messages(conn, settings, 2)
        conn.execute(
            "INSERT INTO messages (id, session_id, role, kind, content, partial, created_at)"
            " VALUES ('p0', ?, 'assistant', 'text', '', 1, '2026-12-16T00:00:09.000Z')",
            (session.id,),
        )
        conn.commit()
        full = sessions.load_full(session.id, limit=10)
        assert full["messages_total"] == 2
        assert all(i != "p0" for i in _msg_ids(full))

    def test_unknown_cursor_raises_not_found(self, conn, settings):
        sessions, session = self._session_with_messages(conn, settings, 1)
        with pytest.raises(Exception) as exc_info:
            sessions.load_full(session.id, since="ghost")
        assert getattr(exc_info.value, "status_code", None) == 404

    def test_missing_files_render_placeholder_via_batch_lookup(self, conn, settings):
        sessions = SessionService(conn, settings)
        record = sessions.files.save_upload(filename="kept.txt", content=b"real file")
        session = sessions.create(
            goal="two files", file_ids=[record.id, "deleted-id"]
        )
        full = sessions.load_full(session.id)
        by_id = {f["id"]: f for f in full["selected_files"]}
        assert by_id[record.id]["display_name"] == "kept.txt"
        assert by_id["deleted-id"]["status"] == "missing"

    def test_selected_files_never_falls_back_to_per_file_gets(
        self, conn, settings, monkeypatch
    ):
        sessions = SessionService(conn, settings)
        record = sessions.files.save_upload(filename="kept.txt", content=b"real file")
        session = sessions.create(goal="batch lookup", file_ids=[record.id])

        def explode(*args, **kwargs):
            raise AssertionError("load_full regressed to per-file get() lookups")

        monkeypatch.setattr(sessions.files, "get", explode)
        full = sessions.load_full(session.id, limit=5)
        assert [f["id"] for f in full["selected_files"]] == [record.id]

    def test_endpoint_accepts_limit_and_since(self, client, conn, settings):
        sessions = SessionService(conn, settings)
        session = sessions.create(goal="endpoint bounds", file_ids=[])
        for i in range(3):
            conn.execute(
                "INSERT INTO messages (id, session_id, role, kind, content, partial, created_at)"
                " VALUES (?, ?, 'user', 'text', ?, 0, ?)",
                (f"e{i}", session.id, f"endpoint message {i}", f"2026-12-16T00:00:0{i}.000Z"),
            )
        conn.commit()

        bounded = client.get(f"/api/sessions/{session.id}", params={"limit": 1}).json()
        assert [m["id"] for m in bounded["messages"]] == ["e2"]
        assert bounded["messages_total"] == 3

        delta = client.get(f"/api/sessions/{session.id}", params={"since": "e0"}).json()
        assert [m["id"] for m in delta["messages"]] == ["e1", "e2"]

        assert client.get(
            f"/api/sessions/{session.id}", params={"limit": 0}
        ).status_code == 422

        assert client.get(
            f"/api/sessions/{session.id}", params={"since": "nope"}
        ).status_code == 404