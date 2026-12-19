from __future__ import annotations

import sqlite3

from fastapi import APIRouter, Depends

from app.api.deps import require_configured
from app.config import Settings, get_app_settings
from app.db import get_conn
from app.llm.client import LLMClient, get_llm_client
from app.models import StructuredOutputRequest, StructuredOutputResponse
from app.services.sessions import SessionService
from app.services.structured_outputs import StructuredOutputService

router = APIRouter(prefix="/api")


@router.post(
    "/sessions/{session_id}/outputs",
    response_model=StructuredOutputResponse,
)
async def generate_output(
    session_id: str,
    body: StructuredOutputRequest,
    llm: LLMClient = Depends(get_llm_client),
    settings: Settings = Depends(get_app_settings),
    conn: sqlite3.Connection = Depends(get_conn),
):
    require_configured(settings)
    return await StructuredOutputService(conn, settings).generate(session_id, body, llm)


@router.get("/sessions/{session_id}/outputs")
async def list_outputs(
    session_id: str,
    conn: sqlite3.Connection = Depends(get_conn),
    settings: Settings = Depends(get_app_settings),
) -> dict:
    """Persisted artifacts for a session, oldest first.

    Additive read surface: every successful POST above stored its full
    envelope in ``generated_outputs``, so a page refresh can re-render
    figures/quizzes/todos/latex without regenerating them.
    """
    SessionService(conn, settings).get(session_id)
    outputs = StructuredOutputService(conn, settings).list_outputs(session_id)
    return {"outputs": outputs}
