"""Phase-recovery gate regressions (session-flow-polish section, backend lane).

Reproduces the prod dead-end signature (session e4ebd86c): phase stuck at
'plan', plan_json NULL, ZERO plan_nodes rows, all probe questions answered
and graded, last teach message partial=1 cut mid-sentence. Before the gate,
Continue could never approve a plan that did not exist and nothing rebuilt
it -- the learner was stranded. After the gate, the next turn rebuilds the
plan through PlansService and ships a build_plan frame so the flow resumes.

Fake-LLM unit style per tests/conftest.py conventions: real FastAPI app via
the client fixture, FakeLLM over dependency override, wedge state written
straight into SQLite.
"""
from __future__ import annotations

import json
import sqlite3

from tests.conftest import sse_events

PLAN_JSON = json.dumps(
    {
        "nodes": [
            {
                "node_key": "g1",
                "title": "Graph basics",
                "description": "Vertices and edges",
                "depends_on": [],
            },
            {
                "node_key": "g2",
                "title": "Walks and paths",
                "description": "Sequences of edges",
                "depends_on": ["g1"],
            },
        ]
    }
)


def _create_session(client):
    response = client.post(
        "/api/sessions",
        json={"goal": "learn graphs", "file_ids": [], "grounding_mode": "grounded"},
    )
    assert response.status_code == 200, response.text
    return response.json()


def _db(settings) -> sqlite3.Connection:
    connection = sqlite3.connect(str(settings.db_path))
    connection.row_factory = sqlite3.Row
    return connection


def _wedge_dead_end(settings, session_id: str, *, answered_probes: int = 5) -> None:
    """Write the exact prod failure state into the DB."""
    options_json = json.dumps(["alpha", "beta"])
    conn = _db(settings)
    try:
        conn.execute(
            "UPDATE sessions SET phase = 'plan', plan_json = NULL WHERE id = ?",
            (session_id,),
        )
        conn.execute("DELETE FROM plan_nodes WHERE session_id = ?", (session_id,))
        for index in range(answered_probes):
            conn.execute(
                "INSERT INTO quiz_questions (id, session_id, kind, topic,"
                " difficulty, question, options_json, correct_index,"
                " explanation, status, user_choice, outcome, created_at,"
                " answered_at) VALUES (?, ?, 'probe', 'graphs', 2, ?, ?, 0,"
                " 'because', 'answered', 0, 'correct',"
                " '2026-12-01T00:00:00.000Z', '2026-12-01T00:00:01.000Z')",
                (f"wedge-q{index}", session_id, f"Probe {index}?", options_json),
            )
        # interrupted stream: partial row holding real text, cut mid-sentence
        conn.execute(
            "INSERT INTO messages (id, session_id, role, kind, content,"
            " citations_json, partial, created_at) VALUES (?, ?, 'assistant',"
            " 'text', 'Let us begin with the', '[]', 1,"
            " '2026-12-01T00:01:00.000Z')",
            ("wedge-msg", session_id),
        )
        conn.commit()
    finally:
        conn.close()


def _counts(settings, session_id: str) -> tuple[int, str]:
    conn = _db(settings)
    try:
        nodes = conn.execute(
            "SELECT COUNT(*) AS n FROM plan_nodes WHERE session_id = ?",
            (session_id,),
        ).fetchone()["n"]
        phase = conn.execute(
            "SELECT phase FROM sessions WHERE id = ?", (session_id,)
        ).fetchone()["phase"]
        return nodes, phase
    finally:
        conn.close()


def _plan_frames(events) -> list[dict]:
    return [
        e for e in events if e["type"] == "tool_result" and e["name"] == "build_plan"
    ]


def test_dead_end_un_wedges_on_next_turn(client, override_llm, settings):
    session = _create_session(client)
    _wedge_dead_end(settings, session["id"])
    override_llm.complete_json_responses = [PLAN_JSON]

    with client.stream(
        "POST",
        f"/api/sessions/{session['id']}/turns",
        json={"message": "where were we?", "client_msg_id": "r1"},
    ) as response:
        events = list(sse_events(response))

    frames = _plan_frames(events)
    assert len(frames) == 1
    assert len(frames[0]["nodes"]) == 2
    assert frames[0]["summary"] == "plan ready: 2 nodes"
    assert events[-1]["type"] == "done"

    nodes, phase = _counts(settings, session["id"])
    assert nodes == 2
    assert phase == "plan"

    # the interrupted partial-with-content message must SURVIVE the repair:
    # real-text partial rows belong to the retry flow, not the ghost sweep
    conn = _db(settings)
    try:
        row = conn.execute(
            "SELECT content, partial FROM messages WHERE id = 'wedge-msg'"
        ).fetchone()
    finally:
        conn.close()
    assert row is not None
    assert row["content"] == "Let us begin with the"
    assert row["partial"] == 1

    # recovery is idempotent: the gate must stay silent once nodes exist
    with client.stream(
        "POST",
        f"/api/sessions/{session['id']}/turns",
        json={"message": "continue teaching", "client_msg_id": "r2"},
    ) as response:
        events = list(sse_events(response))
    assert _plan_frames(events) == []


def test_no_recovery_without_graded_evidence(client, override_llm, settings):
    # a plan-phase session with zero nodes and NO evidence yet must NOT
    # trigger the planner: the normal first-turn flow owns plan creation
    session = _create_session(client)
    conn = _db(settings)
    try:
        conn.execute(
            "UPDATE sessions SET phase = 'plan' WHERE id = ?", (session["id"],)
        )
        conn.commit()
    finally:
        conn.close()

    with client.stream(
        "POST",
        f"/api/sessions/{session['id']}/turns",
        json={"message": "hello", "client_msg_id": "n1"},
    ) as response:
        events = list(sse_events(response))

    assert _plan_frames(events) == []
    json_calls = [c for c in override_llm.calls if c["kind"] == "complete_json"]
    assert json_calls == []


def test_healthy_plan_phase_is_untouched(client, override_llm, settings):
    # phase='plan' WITH nodes already present: gate must stay silent
    session = _create_session(client)
    conn = _db(settings)
    try:
        for index, key in enumerate(("g1", "g2")):
            conn.execute(
                "INSERT INTO plan_nodes (id, session_id, node_key, title,"
                " description, depends_on_json, status, position, children_json)"
                " VALUES (?, ?, ?, ?, '', '[]', 'pending', ?, '[]')",
                (f"node-{key}", session["id"], key, f"Node {key}", index),
            )
        conn.execute(
            "UPDATE sessions SET phase = 'plan' WHERE id = ?", (session["id"],)
        )
        conn.commit()
    finally:
        conn.close()

    with client.stream(
        "POST",
        f"/api/sessions/{session['id']}/turns",
        json={"message": "teach me", "client_msg_id": "h1"},
    ) as response:
        events = list(sse_events(response))

    assert _plan_frames(events) == []
    assert events[-1]["type"] == "done"


def test_gate_degrades_cleanly_when_planner_fails(client, override_llm, settings, monkeypatch):
    # wedged session whose planner call explodes: no build_plan frame, the
    # turn still finishes through the normal path (recovery never crashes it)
    from app.services.plans import PlansService

    async def exploding(self, session_id, llm):
        raise RuntimeError("planner down")

    monkeypatch.setattr(PlansService, "generate_plan", exploding)
    session = _create_session(client)
    _wedge_dead_end(settings, session["id"])

    with client.stream(
        "POST",
        f"/api/sessions/{session['id']}/turns",
        json={"message": "anyway", "client_msg_id": "f1"},
    ) as response:
        events = list(sse_events(response))

    assert _plan_frames(events) == []
    assert events[-1]["type"] == "done"