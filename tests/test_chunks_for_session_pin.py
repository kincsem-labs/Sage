from __future__ import annotations

"""Regression lock for R-06(a): the ready→pair→chunk chain must be single-sourced.

FileService.chunks_for_session replaces the inline 3-call chain that was
duplicated in learning.py and sessions/session.py. This pins that the folded
method returns exactly what the original sequence returned — same rows, same
order — so future edits to either side break here instead of in production
retrieval.
"""

from app.services.files import FileService


def test_chunks_for_session_matches_inline_chain(conn, settings):
    svc = FileService(conn, settings)
    rec = svc.save_upload(
        filename="pin.md", content=b"# Pin body\n\nChunked corpus for R-06.", content_type="text/markdown"
    )
    file_ids = [rec.id]

    # the exact chain the two call sites used to inline:
    ready_ids = svc.get_ready_file_ids(file_ids)
    ready_ids = svc.expand_pairings(ready_ids)
    expected = svc.get_chunks_for_files(ready_ids)

    chunks = svc.chunks_for_session(file_ids)
    assert chunks == expected
    assert len(expected) >= 1  # a real corpus, not an empty-vacuity pass

    # and it degrades gracefully on an empty session (both callers do this)
    assert svc.chunks_for_session([]) == []
