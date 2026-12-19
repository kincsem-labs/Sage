from __future__ import annotations

import asyncio
import json

from app.llm.tools import execute_tool
from app.services.sessions import SessionService
from app.services.sessions.turn import ToolContext


_FIGURE_JSON = json.dumps(
    {
        "title": "Vector addition",
        "html": "<figure><svg viewBox=\"0 0 100 40\">"
        "<line x1=\"5\" y1=\"35\" x2=\"95\" y2=\"5\" stroke=\"#e0a458\"/>"
        "</svg></figure>",
    }
)


def _row_count(conn, session_id: str) -> int:
    row = conn.execute(
        "SELECT COUNT(*) AS n FROM generated_outputs WHERE session_id = ?",
        (session_id,),
    ).fetchone()
    return int(row["n"])


def _tool_ctx(conn, settings, llm):
    service = SessionService(conn, settings)
    session = service.create(
        goal="learn vectors", file_ids=[], grounding_mode="grounded"
    )
    ctx = ToolContext(
        settings=settings,
        session_dict=session.model_dump(),
        chunks=[],
        mastery_summary="",
        mode="grounded",
        llm=llm,
        conn=conn,
        session_id=session.id,
    )
    return session, ctx


def test_tool_figure_is_persisted_and_readable_via_api(
    client, conn, settings, fake_llm
):
    session, ctx = _tool_ctx(conn, settings, fake_llm)
    fake_llm.complete_json_responses = [_FIGURE_JSON]
    result = asyncio.run(
        execute_tool("generate_figure", {"topic": "vector addition"}, ctx)
    )
    assert result.get("error") is None, result
    assert result.get("title") == "Vector addition"
    assert _row_count(conn, session.id) == 1

    listing = client.get(f"/api/sessions/{session.id}/outputs")
    assert listing.status_code == 200, listing.text
    outputs = listing.json()["outputs"]
    assert len(outputs) == 1
    record = outputs[0]
    assert record["kind"] == "figure"
    assert record["title"] == "Vector addition"
    assert record["status"] == "validated"
    assert record["payload"]["output_id"] == record["id"]
    assert record["payload"]["kind"] == "figure"
    assert record["payload"]["content"]["title"] == "Vector addition"
    assert record["payload"]["content"]["html"].startswith("<figure")
    assert record["payload"]["validation"]["status"] == "validated"


def test_failed_figure_generation_stores_nothing(conn, settings, fake_llm):
    session, ctx = _tool_ctx(conn, settings, fake_llm)
    blank = json.dumps({"title": "", "html": ""})
    fake_llm.complete_json_responses = [blank, blank]
    result = asyncio.run(
        execute_tool("generate_figure", {"topic": "anything"}, ctx)
    )
    assert isinstance(result.get("error"), str) and result["error"], result
    assert _row_count(conn, session.id) == 0


def test_retry_to_success_writes_exactly_one_row(conn, settings, fake_llm):
    session, ctx = _tool_ctx(conn, settings, fake_llm)
    no_svg = json.dumps({"title": "Broken", "html": "<figure>text only</figure>"})
    fake_llm.complete_json_responses = [no_svg, _FIGURE_JSON]
    result = asyncio.run(
        execute_tool("generate_figure", {"topic": "vector addition"}, ctx)
    )
    assert result.get("error") is None, result
    assert result.get("title") == "Vector addition"
    assert _row_count(conn, session.id) == 1


def test_unsupported_kind_persists_nothing(conn, settings, fake_llm):
    session, ctx = _tool_ctx(conn, settings, fake_llm)
    fake_llm.complete_json_responses = [_FIGURE_JSON]
    result = asyncio.run(execute_tool("generate_latex", {"topic": "x"}, ctx))
    assert result == {"error": "unsupported_output_kind"}, result
    assert _row_count(conn, session.id) == 0