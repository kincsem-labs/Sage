from __future__ import annotations

import sqlite3

from fastapi import APIRouter, Depends, HTTPException
from fastapi.responses import JSONResponse
from pydantic import BaseModel, Field

from app.config import Settings, get_app_settings
from app.db import get_conn
from app.llm.client import LLMClient, get_llm_client
from app.models import GroundingMode, Session, SessionCreate
from app.services.sessions import SessionService
# Live auto-title: derivation lives in app/services/titles.py, shared with
# the in-turn push in sessions/turn.py, so the REST endpoint and the SSE
# {"type":"title"} event can never drift apart. Historical local names kept
# as aliases so any importer of this module keeps resolving them.
from app.services.titles import (  # noqa: F401 (parity alias surface)
    build_title_messages,
    sanitize_title,
    title_excerpt,
)
from app.api.deps import require_configured
import logging

logger = logging.getLogger("app")


def _log_exc(logger, exc: BaseException, context: str) -> None:
    """Best-effort failure breadcrumb (audit item R-10). Never raises."""
    try:
        logger.warning("%s: %s: %r", context, type(exc).__name__, exc)
    except Exception:  # pragma: no cover - logging must never throw
        pass
router = APIRouter(prefix="/api")


class SelectFilesBody(BaseModel):
    file_ids: list[str] = Field(default_factory=list)


class PatchSessionBody(BaseModel):
    grounding_mode: GroundingMode


@router.post("/sessions", response_model=Session)
async def create_session(
    body: SessionCreate,
    conn: sqlite3.Connection = Depends(get_conn),
    settings: Settings = Depends(get_app_settings),
) -> Session:
    return SessionService(conn, settings).create(
        goal=body.goal, file_ids=body.file_ids, grounding_mode=body.grounding_mode
    )


@router.get("/sessions", response_model=list[Session])
async def list_sessions(
    limit: int | None = None,
    conn: sqlite3.Connection = Depends(get_conn),
    settings: Settings = Depends(get_app_settings),
) -> list[Session]:
    # PERF-09: limit is applied in SQL (see SessionService.list); the previous
    # load-all-then-slice-in-Python path is gone. Wire format unchanged.
    return SessionService(conn, settings).list(limit=limit)


@router.post("/sessions/bulk-delete")
async def bulk_delete_sessions(
    payload: dict,
    llm: LLMClient = Depends(get_llm_client),
    conn: sqlite3.Connection = Depends(get_conn),
    settings: Settings = Depends(get_app_settings),
) -> dict:
    """Delete many sessions at once. Body: {"ids": [...]} for specific ones,
    or {"keep": [...]} to delete everything EXCEPT the given ids."""
    ids = payload.get("ids")
    keep = payload.get("keep")
    service = SessionService(conn, settings)
    all_ids = [s.id for s in service.list()]
    if isinstance(keep, list):
        to_delete = [i for i in all_ids if i not in keep]
    elif isinstance(ids, list):
        to_delete = [i for i in ids if i in all_ids]
    else:
        from fastapi import HTTPException
        raise HTTPException(422, "provide 'ids' or 'keep'")
    deleted = 0
    for sid in to_delete:
        try:
            llm.cancel_inflight(sid)
            service.delete(sid)
            deleted += 1
        except Exception as _exc:
            _log_exc(logger, _exc, 'sessions')
    return {"deleted": deleted}


@router.get("/sessions/{session_id}")
async def get_session(
    session_id: str,
    limit: int | None = None,
    since: str | None = None,
    conn: sqlite3.Connection = Depends(get_conn),
    settings: Settings = Depends(get_app_settings),
) -> dict:
    """Full session payload; optional ?limit=N / ?since=<message_id> bound it.

    Both params are additive (SAGE-PERF-05 residual slice): omitting them
    reproduces the historical full response exactly. ``messages_total`` in
    the body reports the visible message count so clients can detect a
    truncated window or pull deltas after reconnects.
    """
    if limit is not None and limit <= 0:
        raise HTTPException(422, "limit must be a positive integer")
    return SessionService(conn, settings).load_full(
        session_id, limit=limit, since=since
    )


@router.post("/sessions/{session_id}/files", response_model=Session)
async def select_session_files(
    session_id: str,
    body: SelectFilesBody,
    conn: sqlite3.Connection = Depends(get_conn),
    settings: Settings = Depends(get_app_settings),
) -> Session:
    return SessionService(conn, settings).select_files(session_id, body.file_ids)


@router.patch("/sessions/{session_id}", response_model=Session)
async def patch_session(
    session_id: str,
    body: PatchSessionBody,
    conn: sqlite3.Connection = Depends(get_conn),
    settings: Settings = Depends(get_app_settings),
) -> Session:
    return SessionService(conn, settings).update_grounding(
        session_id, body.grounding_mode
    )


@router.post("/sessions/{session_id}/title", response_model=Session)
async def generate_session_title(
    session_id: str,
    llm: LLMClient = Depends(get_llm_client),
    conn: sqlite3.Connection = Depends(get_conn),
    settings: Settings = Depends(get_app_settings),
) -> Session:
    require_configured(settings)
    service = SessionService(conn, settings)
    session = service.get(session_id)
    excerpt = title_excerpt(service.files.get_chunks_for_files(session.file_ids))
    prompt = build_title_messages(session.goal, excerpt)
    # a title is prose, and the 32-token cap only means anything once
    # max_tokens reaches the wire (options.num_predict) -- complete_text
    # forwards it; complete_json used to drop it AND force format=json.
    generated, _ = await llm.complete_text(prompt, max_tokens=32, temperature=0.2)
    title = generated or session.goal
    title = sanitize_title(title)
    return service.update_title(session_id, title)


@router.delete("/sessions/{session_id}", status_code=204)
async def delete_session(
    session_id: str,
    llm: LLMClient = Depends(get_llm_client),
    conn: sqlite3.Connection = Depends(get_conn),
    settings: Settings = Depends(get_app_settings),
) -> JSONResponse:
    llm.cancel_inflight(session_id)
    SessionService(conn, settings).delete(session_id)
    return JSONResponse(status_code=204, content=None)
