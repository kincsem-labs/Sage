"""SSE liveness during long tool/artifact generations (backend lane, T3).

Artifact generations can outrun client-side stall watchers (frontend fires
'Still working...' after 90s of SSE silence). The turn loop now races an
in-flight tool call against a short tick window and emits ADDITIVE
{type:'progress'} frames while the wait stretches past one window, so the
stream never goes wire-silent. Tools finishing within a tick emit nothing:
existing frame types stay byte-identical.
"""
from __future__ import annotations

import asyncio
import json

from app.llm.client import get_llm_client
from tests.fakes.fake_llm import FakeLLM

FIGURE_JSON = json.dumps(
    {"title": "Graph shape", "html": "<figure><svg viewBox=\"0 0 10 10\"></svg></figure>"}
)


def _create_session(client):
    response = client.post(
        "/api/sessions",
        json={"goal": "learn graphs", "file_ids": [], "grounding_mode": "grounded"},
    )
    assert response.status_code == 200, response.text
    return response.json()


class SlowFigureLLM(FakeLLM):
    """Nested artifact generation (generate_figure -> complete_json) that
    holds its completion open long enough to cross several tick windows."""

    def __init__(self, delay: float) -> None:
        super().__init__()
        self.delay = delay

    async def complete_json(self, messages, **kwargs):
        self.calls.append({"kind": "complete_json", "messages": list(messages)})
        await asyncio.sleep(self.delay)
        return (FIGURE_JSON, None)


def _turn(scripted_events):
    return [
        {
            "type": "tool_call",
            "name": "generate_figure",
            "arguments": {"topic": "graph cycles"},
            "id": "call_fig",
        },
        *scripted_events,
    ]


def test_slow_tool_generation_emits_progress_frames(
    app, settings, monkeypatch
):
    import app.services.sessions.turn as turn_module
    from fastapi.testclient import TestClient

    monkeypatch.setattr(turn_module, "_PROGRESS_TICK_SECONDS", 0.05)
    fake = SlowFigureLLM(delay=0.4)
    app.dependency_overrides[get_llm_client] = lambda: fake

    session = _create_session(TestClient(app))
    fake.script_tool_events(_turn([{"type": "delta", "delta": "Here is your figure."}]))

    with TestClient(app).stream(
        "POST",
        f"/api/sessions/{session['id']}/turns",
        json={"message": "draw it", "client_msg_id": "live1"},
    ) as response:
        lines = []
        for line in response.iter_lines():
            if line.startswith("data: "):
                lines.append(json.loads(line[6:]))

    progress = [e for e in lines if e.get("type") == "progress"]
    assert progress, "a >0.35s tool wait with 0.05s ticks must emit progress frames"
    assert all(e["stage"] == "tool" for e in progress)
    assert all(e["name"] == "generate_figure" for e in progress)
    assert len(progress) >= 2

    tool_results = [e for e in lines if e.get("type") == "tool_result"]
    assert tool_results, "the tool must still deliver its result frame"
    # first progress lands BEFORE the tool completes
    progress_index = next(i for i, e in enumerate(lines) if e.get("type") == "progress")
    result_index = next(
        i for i, e in enumerate(lines) if e.get("type") == "tool_result"
    )
    assert progress_index < result_index
    assert lines[-1].get("type") == "done"


def test_fast_turns_emit_no_progress_frames(app, settings):
    # ADDITIVE-only guarantee: with the production tick window, a turn whose
    # tools resolve instantly ships zero progress frames -- existing frame
    # types and ordering stay byte-identical
    from fastapi.testclient import TestClient

    fake = FakeLLM()
    app.dependency_overrides[get_llm_client] = lambda: fake
    session = _create_session(TestClient(app))
    fake.script_tool_events(
        [
            {
                "type": "tool_call",
                "name": "record_step_actions",
                "arguments": {
                    "actions": [{"id": "continue", "label": "Continue", "prompt": "go"}]
                },
                "id": "call_a",
            },
            {"type": "delta", "delta": "Quick reply."},
        ]
    )

    with TestClient(app).stream(
        "POST",
        f"/api/sessions/{session['id']}/turns",
        json={"message": "teach", "client_msg_id": "live2"},
    ) as response:
        lines = []
        for line in response.iter_lines():
            if line.startswith("data: "):
                lines.append(json.loads(line[6:]))

    assert [e for e in lines if e.get("type") == "progress"] == []
    assert lines[-1].get("type") == "done"