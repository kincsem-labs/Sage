from __future__ import annotations

import json


def _create_session(client):
    response = client.post(
        "/api/sessions",
        json={"goal": "learn graphs", "file_ids": [], "grounding_mode": "grounded"},
    )
    assert response.status_code == 200
    return response.json()


def test_successful_output_is_persisted_and_readable(
    client, override_llm, settings
):
    session = _create_session(client)
    override_llm.complete_json_responses = [
        json.dumps({"title": "Study Plan", "items": [{"text": "Read chapter"}]})
    ]
    post_response = client.post(
        f"/api/sessions/{session['id']}/outputs",
        json={"output_kind": "todo", "prompt": "Make a study todo"},
    )
    assert post_response.status_code == 200, post_response.text
    envelope = post_response.json()

    list_response = client.get(f"/api/sessions/{session['id']}/outputs")
    assert list_response.status_code == 200, list_response.text
    body = list_response.json()
    assert set(body.keys()) == {"outputs"}
    outputs = body["outputs"]
    assert len(outputs) == 1
    record = outputs[0]
    assert record["id"] == envelope["output_id"]
    assert record["kind"] == "todo"
    assert record["title"] == "Study Plan"
    assert record["status"] == "validated"
    assert record["created_at"]
    assert record["payload"]["kind"] == "todo"
    assert record["payload"]["content"]["items"][0]["text"] == "Read chapter"


def test_outputs_are_ordered_by_creation(client, override_llm):
    session = _create_session(client)
    kinds_payloads = [
        ("chat", json.dumps({"content": "First."})),
        ("latex", json.dumps({"title": "Notes", "latex": "\\alpha"})),
        (
            "quiz",
            json.dumps(
                {
                    "questions": [
                        {
                            "question": "Q?",
                            "options": ["a", "b"],
                            "correct_index": 0,
                            "explanation": "",
                            "topic": "graphs",
                            "difficulty": 3,
                        }
                    ]
                }
            ),
        ),
    ]
    for kind, payload in kinds_payloads:
        override_llm.complete_json_responses = [payload]
        response = client.post(
            f"/api/sessions/{session['id']}/outputs",
            json={
                "output_kind": kind,
                "prompt": "make one",
                "count": 1 if kind == "quiz" else 3,
            },
        )
        assert response.status_code == 200, response.text
    listing = client.get(f"/api/sessions/{session['id']}/outputs").json()
    stored_kinds = [entry["kind"] for entry in listing["outputs"]]
    timestamps = [entry["created_at"] for entry in listing["outputs"]]
    assert stored_kinds == ["chat", "latex", "quiz"]
    assert timestamps == sorted(timestamps)


def test_failed_generation_stores_nothing(client, override_llm):
    session = _create_session(client)
    # empty content fails validation twice; POST must 4xx
    override_llm.complete_json_responses = [
        json.dumps({"content": ""}),
        json.dumps({"content": ""}),
    ]
    response = client.post(
        f"/api/sessions/{session['id']}/outputs",
        json={"output_kind": "chat", "prompt": "Explain graphs"},
    )
    assert response.status_code >= 400
    listing = client.get(f"/api/sessions/{session['id']}/outputs").json()
    assert listing["outputs"] == []


def test_strict_session_without_chunks_stores_nothing(client, override_llm):
    response = client.post(
        "/api/sessions",
        json={"goal": "learn graphs", "file_ids": [], "grounding_mode": "strict"},
    )
    assert response.status_code == 200
    session = response.json()
    override_llm.complete_json_responses = [
        json.dumps({"content": "should not be used"})
    ]
    post_response = client.post(
        f"/api/sessions/{session['id']}/outputs",
        json={"output_kind": "chat", "prompt": "Explain graphs"},
    )
    assert post_response.status_code >= 400
    listing = client.get(f"/api/sessions/{session['id']}/outputs").json()
    assert listing["outputs"] == []


def test_outputs_listing_scoped_to_session(client, override_llm):
    first = _create_session(client)
    second = _create_session(client)
    override_llm.complete_json_responses = [
        json.dumps({"content": "Only for the first session."})
    ]
    post_response = client.post(
        f"/api/sessions/{first['id']}/outputs",
        json={"output_kind": "chat", "prompt": "Explain graphs"},
    )
    assert post_response.status_code == 200, post_response.text
    listing = client.get(f"/api/sessions/{second['id']}/outputs").json()
    assert listing["outputs"] == []


def test_outputs_listing_unknown_session_404s(client):
    response = client.get("/api/sessions/nope-does-not-exist/outputs")
    assert response.status_code == 404