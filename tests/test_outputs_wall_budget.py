from __future__ import annotations

import asyncio
import json
import time

import httpx
import pytest
from pydantic import ValidationError

from app.config import Settings
from app.db import init_db, open_db
from app.errors import ModelOutputError
from app.llm.client import get_llm_client
from app.main import create_app
from app.models import StructuredOutputRequest
from app.services.sessions import SessionService
from app.services.structured_outputs import StructuredOutputService
from tests.fakes.fake_llm import FakeLLM

BUDGET_SECONDS = 0.2
OUTER_GUARD_SECONDS = 5.0


class HangingLLM(FakeLLM):
    async def complete_json(self, messages, **kwargs):
        self.calls.append({"kind": "complete_json", "messages": list(messages)})
        await asyncio.sleep(3600)
        return (None, None)  # pragma: no cover


def _settings(tmp_path, **updates) -> Settings:
    base = Settings(
        data_dir=tmp_path / "data",
        api_key="test-key",
        api_url="http://127.0.0.1:9/v1",
        model="test-model",
        streaming=True,
        sage_password="",
        sage_allow_no_auth=True,
    )
    if updates:
        base = base.model_copy(update=updates)
    return base


def _service(tmp_path, settings):
    db_path = tmp_path / "t.db"
    init_db(db_path, settings)
    conn = open_db(db_path)
    return conn, SessionService(conn, settings), StructuredOutputService(conn, settings)


def test_stalled_provider_is_bounded_by_wall_budget(tmp_path):
    settings = _settings(tmp_path, artifact_timeout_seconds=BUDGET_SECONDS)
    conn, sessions, svc = _service(tmp_path, settings)
    session = sessions.create(goal="learn graphs", file_ids=[], grounding_mode="grounded")
    llm = HangingLLM()
    request = StructuredOutputRequest(output_kind="chat", prompt="Explain graphs")

    async def scenario():
        started = time.monotonic()
        with pytest.raises(ModelOutputError) as excinfo:
            await asyncio.wait_for(
                svc.generate(session.id, request, llm), timeout=OUTER_GUARD_SECONDS
            )
        return time.monotonic() - started, excinfo.value

    try:
        elapsed, error = asyncio.run(scenario())
    except asyncio.TimeoutError:
        pytest.fail(
            "UNBOUNDED: generate() hung past the stalled provider; "
            "no wall-clock budget fired"
        )
    assert error.retryable is True
    assert "generation_timeout" in str(error.detail)
    assert elapsed < OUTER_GUARD_SECONDS, f"timeout took {elapsed:.1f}s"


def test_fast_response_unaffected_under_budget(tmp_path):
    settings = _settings(tmp_path, artifact_timeout_seconds=30.0)
    conn, sessions, svc = _service(tmp_path, settings)
    session = sessions.create(goal="learn graphs", file_ids=[], grounding_mode="grounded")
    llm = FakeLLM()
    llm.complete_json_responses = [json.dumps({"content": "A graph has nodes."})]
    request = StructuredOutputRequest(output_kind="chat", prompt="Explain graphs")

    envelope = asyncio.run(svc.generate(session.id, request, llm))
    assert envelope.kind == "chat"
    assert envelope.content.content == "A graph has nodes."
    assert envelope.validation.attempts == 1


def test_outputs_endpoint_returns_retryable_timeout_envelope(tmp_path):
    settings = _settings(tmp_path, artifact_timeout_seconds=BUDGET_SECONDS)
    app = create_app(settings)
    app.dependency_overrides[get_llm_client] = lambda: HangingLLM()

    async def scenario():
        async with httpx.AsyncClient(
            transport=httpx.ASGITransport(app=app), base_url="http://test"
        ) as ac:
            created = await ac.post(
                "/api/sessions",
                json={"goal": "learn graphs", "file_ids": [], "grounding_mode": "grounded"},
            )
            assert created.status_code == 200, created.text
            session_id = created.json()["id"]
            return await asyncio.wait_for(
                ac.post(
                    f"/api/sessions/{session_id}/outputs",
                    json={"output_kind": "chat", "prompt": "Explain graphs"},
                ),
                timeout=OUTER_GUARD_SECONDS,
            )

    try:
        response = asyncio.run(scenario())
    except asyncio.TimeoutError:
        pytest.fail(
            "UNBOUNDED: POST /outputs hung past the stalled provider; "
            "no wall-clock budget fired"
        )
    assert response.status_code == 422, response.text
    body = response.json()["error"]
    assert body["code"] == "model_output"
    assert body["retryable"] is True
    assert "generation_timeout" in str(body["detail"])


def test_budget_knob_contract():
    assert Settings(api_key="k", api_url="http://x/v1", model="m").artifact_timeout_seconds == 240.0
    import os

    os.environ["SAGE_ARTIFACT_TIMEOUT"] = "7.5"
    try:
        parsed = Settings(api_key="k", api_url="http://x/v1", model="m")
        assert parsed.artifact_timeout_seconds == 7.5
    finally:
        del os.environ["SAGE_ARTIFACT_TIMEOUT"]
    with pytest.raises(ValidationError):
        Settings(
            api_key="k", api_url="http://x/v1", model="m", artifact_timeout_seconds=-1
        )