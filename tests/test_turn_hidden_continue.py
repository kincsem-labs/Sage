"""Characterization tests for the server-orchestrated hidden-continue flow.

Commissioned as refactor-map item R-03: the `[continue-lesson]` marker path in
turn.py (intercepted BEFORE the model loop in phases plan/teach/remediate) is
scheduled for decomposition under R-05, so its CURRENT wire shape, DB effects,
and phase transitions are pinned here before anything moves. Driven through
the public SessionService.turn API with the repo's FakeLLM; post-turn state is
verified on a fresh connection because turn() closes its own conn in finally.

Pinned surfaces:
- event shape: exactly [tool_result(check), done]; NO meta event, no deltas
- zero chat-model (stream) calls on the intercepted path
- plan-phase approval of the first node before the check fires
- remediate-phase re-check on the SAME node (no advance)
- pending-check reuse: a second continue burns no LLM calls at all
- the marker never persists literally; history stores '(continue)'
- the invisible partial=1 assistant marker row left behind per click
- replay semantics: a repeated client_msg_id RE-RUNS, never replays
- fall-through phases (setup/check) route the marker through the model loop
  as the plain word 'continue'
"""
from __future__ import annotations

import asyncio
import json
import sqlite3

from app.services.learning import LearningService
from app.services.plans import PlansService
from app.services.sessions import SessionService
from app.services.sessions.turn import HIDDEN_CONTINUE_PROMPT
from app.util import utc_now
from tests.fakes.fake_llm import FakeLLM


async def _collect(generator):
    return [event async for event in generator]


async def _never_disconnected() -> bool:
    return False


_CHECK_ONE = json.dumps(
    [
        {
            "question": "Which part stops a recursion?",
            "options": ["The base case", "The loop counter"],
            "correct_index": 0,
            "explanation": "The base case terminates the chain.",
            "topic": None,
            "difficulty": 3,
        }
    ]
)

_CHECK_TWO = json.dumps(
    [
        {
            "question": "What ends the descent?",
            "options": ["The base case", "A global"],
            "correct_index": 0,
            "explanation": "Same idea, fresh stem.",
            "topic": None,
            "difficulty": 3,
        }
    ]
)

_PLAN_TWO = json.dumps(
    {
        "nodes": [
            {"node_key": "k1", "title": "Basics", "depends_on": []},
            {"node_key": "k2", "title": "Advanced", "depends_on": ["k1"]},
        ]
    }
)


def _open(settings) -> sqlite3.Connection:
    conn = sqlite3.connect(str(settings.db_path), check_same_thread=False)
    conn.row_factory = sqlite3.Row
    return conn


def _run_turn(settings, session_id: str, text: str, llm, client_msg_id: str):
    """One full turn on a fresh service/connection; returns SSE events."""
    service = SessionService(_open(settings), settings)
    return asyncio.run(
        _collect(
            service.turn(
                session_id,
                text,
                client_msg_id=client_msg_id,
                llm=llm,
                is_disconnected=_never_disconnected,
            )
        )
    )


def _planned(conn, settings, fake_llm):
    session = SessionService(conn, settings).create("learn recursion", [])
    fake_llm.complete_json_responses = [_PLAN_TWO]
    asyncio.run(PlansService(conn, settings).generate_plan(session.id, fake_llm))
    return session


def _messages(conn, session_id):
    return [
        (row["role"], row["content"], row["partial"])
        for row in conn.execute(
            "SELECT role, content, partial FROM messages WHERE session_id = ? "
            "ORDER BY created_at, rowid",
            (session_id,),
        )
    ]


# ---------------------------------------------------------------------------
# intercepted path: teach phase
# ---------------------------------------------------------------------------


def test_teach_phase_marker_intercepted_before_the_model_loop(conn, settings):
    session = _planned(conn, settings, FakeLLM())
    PlansService(conn, settings).approve(session.id)
    assert SessionService(conn, settings).get(session.id).phase == "teach"

    fake_llm = FakeLLM()
    fake_llm.complete_json_responses = [_CHECK_ONE]
    events = _run_turn(settings, session.id, HIDDEN_CONTINUE_PROMPT, fake_llm, "hc1")

    # exact wire shape: no meta, no deltas, check card then done
    assert [e["type"] for e in events] == ["tool_result", "done"]
    check_event = events[0]
    assert check_event["name"] == "check"
    assert check_event["summary"] == "check question ready"
    assert len(check_event["questions"]) == 1
    done = events[1]
    assert done["message_id"] is None
    assert done["client_msg_id"] == "hc1"
    assert done["replayed"] is False
    assert done["actions"] == []
    assert done["web_sources"] == []

    # the chat model is NEVER invoked; only the structured question call is
    kinds = [call["kind"] for call in fake_llm.calls]
    assert kinds == ["complete_json"], f"unexpected LLM traffic: {kinds}"

    # phase advanced to check; the visible history shows '(continue)', never
    # the literal marker
    assert SessionService(_open(settings), settings).get(session.id).phase == "check"
    rows = _messages(_open(settings), session.id)
    assert ("user", "(continue)", 0) in rows
    assert not any(HIDDEN_CONTINUE_PROMPT in (content or "") for _, content, _ in rows)


def test_plan_phase_continue_approves_first_node_then_checks_it(conn, settings):
    session = _planned(conn, settings, FakeLLM())
    assert SessionService(conn, settings).get(session.id).phase == "plan"

    fake_llm = FakeLLM()
    fake_llm.complete_json_responses = [_CHECK_ONE]
    events = _run_turn(settings, session.id, HIDDEN_CONTINUE_PROMPT, fake_llm, "hc2")

    assert [e["type"] for e in events] == ["tool_result", "done"]
    fresh = SessionService(_open(settings), settings)
    updated = fresh.get(session.id)
    # the plan-turn prose taught node 1, so approve made it current, then the
    # check targeted exactly that node
    k1 = _open(settings).execute(
        "SELECT id, status FROM plan_nodes WHERE session_id = ? AND node_key = 'k1'",
        (session.id,),
    ).fetchone()
    assert updated.current_node_id == k1["id"]
    assert updated.phase == "check"
    assert events[0]["questions"][0]["topic"] == "Basics"
    k2 = _open(settings).execute(
        "SELECT status FROM plan_nodes WHERE session_id = ? AND node_key = 'k2'",
        (session.id,),
    ).fetchone()
    assert k2["status"] == "pending"


def test_remediate_continue_fires_a_fresh_check_on_the_same_node(conn, settings):
    session = _planned(conn, settings, FakeLLM())
    PlansService(conn, settings).approve(session.id)
    learning = LearningService(conn, settings)
    fake_llm = FakeLLM()
    fake_llm.complete_json_responses = [_CHECK_ONE]
    check = asyncio.run(learning.generate_check(session.id, fake_llm))
    qid = check["questions"][0]["id"]
    wrong = learning.answer_quiz(session.id, qid, 1)
    assert wrong["session"]["phase"] == "remediate"
    node_before = wrong["session"]["current_node_id"]

    # the marker from remediate re-issues a check (fresh LLM round) WITHOUT
    # advancing the plan; the model then re-teaches the same node
    fake_two = FakeLLM()
    fake_two.complete_json_responses = [_CHECK_TWO]
    events = _run_turn(settings, session.id, HIDDEN_CONTINUE_PROMPT, fake_two, "hc3")
    assert [e["type"] for e in events] == ["tool_result", "done"]
    fresh_stem = events[0]["questions"][0]["question"]
    assert fresh_stem != check["questions"][0]["question"]
    assert [c["kind"] for c in fake_two.calls] == ["complete_json"]
    updated = SessionService(_open(settings), settings).get(session.id)
    assert updated.phase == "check"
    assert updated.current_node_id == node_before


def test_existing_pending_check_is_reused_with_zero_llm_calls(conn, settings):
    session = _planned(conn, settings, FakeLLM())
    PlansService(conn, settings).approve(session.id)
    seeder = FakeLLM()
    seeder.complete_json_responses = [_CHECK_ONE]
    stored = asyncio.run(LearningService(conn, settings).generate_check(session.id, seeder))
    stored_ids = [q["id"] for q in stored["questions"]]
    # put the session back into an interceptable phase (the generator set
    # 'check'); the pending row is what matters for reuse
    SessionService(conn, settings).set_phase(session.id, "teach")

    silent = FakeLLM()  # no scripts at all: ANY model call would show up
    events = _run_turn(settings, session.id, HIDDEN_CONTINUE_PROMPT, silent, "hc4")
    assert [e["type"] for e in events] == ["tool_result", "done"]
    assert silent.calls == [], (
        f"pending check reuse still hit the LLM: {[c['kind'] for c in silent.calls]}"
    )
    assert [q["id"] for q in events[0]["questions"]] == stored_ids


def test_repeated_client_msg_id_reruns_the_flow_instead_of_replaying(conn, settings):
    # The intercepted path never persists a completed assistant row, so the
    # find_message replay guard can never fire for it: a second click with the
    # same client_msg_id simply re-runs (here: reuses the pending check with
    # zero LLM traffic instead of yielding done(replayed=True)).
    session = _planned(conn, settings, FakeLLM())
    PlansService(conn, settings).approve(session.id)
    fake_llm = FakeLLM()
    fake_llm.complete_json_responses = [_CHECK_ONE]
    first = _run_turn(settings, session.id, HIDDEN_CONTINUE_PROMPT, fake_llm, "dup1")
    assert [e["type"] for e in first] == ["tool_result", "done"]
    assert first[1]["replayed"] is False

    SessionService(conn, settings).set_phase(session.id, "teach")
    silent = FakeLLM()
    second = _run_turn(settings, session.id, HIDDEN_CONTINUE_PROMPT, silent, "dup1")
    assert [e["type"] for e in second] == ["tool_result", "done"]
    assert second[1]["replayed"] is False
    assert silent.calls == []


# ---------------------------------------------------------------------------
# DB residue: the invisible partial marker
# ---------------------------------------------------------------------------


def test_intercepted_turn_leaves_an_invisible_partial_marker_row(conn, settings):
    # KNOWN QUIRK (manager triages): save_partial_marker runs BEFORE the
    # interception, and the finally block only persists NON-EMPTY partial
    # content -- so every hidden continue leaves an orphan assistant row with
    # partial=1 and empty content behind. It is filtered out of load_full
    # history (partial=0 OR content!='') so the UI never shows it, but the
    # row occupies its client_msg_id slot forever and keeps find_message
    # returning a partial match for that id. Pinned as-is, not fixed.
    session = _planned(conn, settings, FakeLLM())
    PlansService(conn, settings).approve(session.id)
    fake_llm = FakeLLM()
    fake_llm.complete_json_responses = [_CHECK_ONE]
    _run_turn(settings, session.id, HIDDEN_CONTINUE_PROMPT, fake_llm, "residue1")

    check_conn = _open(settings)
    row = check_conn.execute(
        "SELECT role, content, partial FROM messages "
        "WHERE session_id = ? AND client_msg_id = 'residue1' AND role = 'assistant'",
        (session.id,),
    ).fetchone()
    assert row is not None
    assert row["partial"] == 1 and row["content"] == ""
    full = SessionService(check_conn, settings).load_full(session.id)
    assert all(m.client_msg_id != "residue1" for m in full["messages"])


# ---------------------------------------------------------------------------
# fall-through phases: marker handled as ordinary text
# ---------------------------------------------------------------------------


def test_check_phase_marker_falls_through_to_the_model_as_plain_continue(conn, settings):
    # Quirk pin: only plan/teach/remediate intercept the marker. With a check
    # card pending (phase 'check'), a continued click runs a FULL model turn
    # whose user text is the literal word 'continue' -- the model is expected
    # to nudge the learner at the pending card (lesson_state.pending_questions
    # carries it). Pinned as current behavior.
    session = _planned(conn, settings, FakeLLM())
    PlansService(conn, settings).approve(session.id)
    fake_llm = FakeLLM()
    fake_llm.complete_json_responses = [_CHECK_ONE]
    asyncio.run(LearningService(conn, settings).generate_check(session.id, fake_llm))
    assert SessionService(conn, settings).get(session.id).phase == "check"

    model_llm = FakeLLM()
    model_llm.script("continue", "Pick an answer above to keep going.")
    events = _run_turn(settings, session.id, HIDDEN_CONTINUE_PROMPT, model_llm, "fall1")

    types = [e["type"] for e in events]
    assert types[0] == "meta" and types[-1] == "done"
    assert "delta" in types
    stream_calls = [c for c in model_llm.calls if c["kind"] == "stream"]
    assert len(stream_calls) == 1
    last_user = [m for m in stream_calls[0]["messages"] if m.get("role") == "user"][-1]
    assert last_user["content"] == "continue"
    done = events[-1]
    assert done["message_id"] is not None


def test_setup_phase_marker_also_runs_a_plain_model_turn(conn, settings):
    session = SessionService(conn, settings).create("learn recursion", [])
    fake_llm = FakeLLM()
    fake_llm.script("continue", "Welcome! What would you like to learn?")
    events = _run_turn(settings, session.id, HIDDEN_CONTINUE_PROMPT, fake_llm, "fall2")
    assert events[0]["type"] == "meta"
    assert events[-1]["type"] == "done"
    rows = _messages(_open(settings), session.id)
    assert ("user", "(continue)", 0) in rows
    assert not any(HIDDEN_CONTINUE_PROMPT in (content or "") for _, content, _ in rows)


def test_marker_survives_whitespace_but_only_when_trimmed_exact(conn, settings):
    # The comparison is user_text.strip() == HIDDEN_CONTINUE_PROMPT, so padded
    # markers still intercept; a decorated variant does NOT.
    session = SessionService(conn, settings).create("learn recursion", [])
    fake_llm = FakeLLM()
    fake_llm.script("continue", "Model saw the rewritten continue.")
    events = _run_turn(settings, session.id, f"  {HIDDEN_CONTINUE_PROMPT} \n", fake_llm, "ws1")
    # padded marker matches after strip(): setup is NOT an intercepted phase,
    # so this runs a plain model turn (a stream call) -- but never persists
    # the literal marker. The deterministic opening-probe backstop may add one
    # structured call afterwards; we only assert the streaming model turn ran.
    kinds = [c["kind"] for c in fake_llm.calls]
    assert "stream" in kinds
    rows_ws = _messages(_open(settings), session.id)
    assert ("user", "(continue)", 0) in rows_ws
    assert not any(HIDDEN_CONTINUE_PROMPT in (content or "") for _, content, _ in rows_ws)

    other = SessionService(conn, settings).create("learn recursion", [])
    SessionService(conn, settings).set_phase(other.id, "teach")
    strict_fake = FakeLLM()
    strict_fake.complete_json_responses = [_CHECK_ONE]
    decorated = f"Please {HIDDEN_CONTINUE_PROMPT} now"
    events = _run_turn(settings, other.id, decorated, strict_fake, "ws2")
    # not an exact marker match: a normal model turn happens
    assert [c["kind"] for c in strict_fake.calls] == ["stream"]
    assert any(e["type"] == "delta" for e in events)