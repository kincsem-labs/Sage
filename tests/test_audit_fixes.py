from __future__ import annotations

"""regression pins for the 2026-12-15 audit fixes."""

import asyncio

import pytest

from app.llm.tools import execute_tool
from app.services.sessions import SessionService
from app.services.sessions.turn import ToolContext


def test_load_full_mastery_is_session_scoped(conn, settings):
    # load_full used to SELECT * FROM mastery_topics with no session filter,
    # so GET /api/sessions/{id} leaked mastery rows from every session
    sessions = SessionService(conn, settings)
    first = sessions.create(goal="learn algebra", file_ids=[], grounding_mode="grounded")
    second = sessions.create(goal="learn biology", file_ids=[], grounding_mode="grounded")
    conn.execute(
        "INSERT INTO mastery_topics (session_id, topic, label, confidence) VALUES (?, ?, ?, ?)",
        (first.id, "algebra", "algebra", 0.9),
    )
    conn.execute(
        "INSERT INTO mastery_topics (session_id, topic, label, confidence) VALUES (?, ?, ?, ?)",
        (second.id, "biology", "biology", 0.8),
    )
    conn.commit()

    full_first = sessions.load_full(first.id)
    assert [row["label"] for row in full_first["mastery"]] == ["algebra"]
    full_second = sessions.load_full(second.id)
    assert [row["label"] for row in full_second["mastery"]] == ["biology"]


def test_upload_mime_ignores_client_content_type(client):
    # a .txt uploaded with a text/html content type used to be stored and
    # served inline with that mime — stored XSS on the app origin
    response = client.post(
        "/api/files",
        files={"files": ("notes.txt", b"<script>alert(1)</script>", "text/html")},
    )
    assert response.status_code == 200, response.text
    record = response.json()[0]
    assert record["mime_type"] == "text/plain"
    download = client.get(f"/api/files/{record['id']}/download")
    assert download.headers.get("x-content-type-options") == "nosniff"


def test_hallucinated_generate_kind_is_rejected(conn, settings, fake_llm):
    # dispatch routes any generate_* name to _run_generate; a hallucinated
    # generate_mermaid used to produce a real (unvalidated) mermaid artifact
    service = SessionService(conn, settings)
    session = service.create(goal="learn recursion", file_ids=[], grounding_mode="grounded")
    ctx = ToolContext(
        settings=settings,
        session_dict=session.model_dump(),
        chunks=[],
        mastery_summary="",
        mode="grounded",
        llm=fake_llm,
        conn=conn,
        session_id=session.id,
    )
    result = asyncio.run(execute_tool("generate_mermaid", {"topic": "recursion"}, ctx))
    assert result == {"error": "unsupported_output_kind"}


def test_embed_fallback_follows_configured_api_url(settings):
    from app.services.embed_retrieval import EmbedFallback

    # the fallback was hardcoded to localhost:11434 and failed silently
    # under compose or the brot proxy, leaving production lexical-only
    fallback = EmbedFallback(settings.model_copy(update={"api_url": "http://127.0.0.1:9/v1"}))
    assert fallback.embed_url == "http://127.0.0.1:9/api/embed"
    plain = EmbedFallback(settings.model_copy(update={"api_url": "http://host:1234"}))
    assert plain.embed_url == "http://host:1234/api/embed"


def test_llm_client_core_defines_logger():
    # core.py called logger.info/error with no logger defined; the NameError
    # was swallowed, so cancellation and connection logging silently vanished
    from app.llm.client import core

    assert hasattr(core, "logger")
