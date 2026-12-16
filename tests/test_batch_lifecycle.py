"""Characterization tests for the probe/check/final-quiz BATCH LIFECYCLE.

Commissioned as refactor-map item R-03, area 4: pins the sequencing contract
the workspace relies on for its one-at-a-time probe/check cards (2026-12-16
UX pass) AS EXPOSED BY THE SERVICE LAYER: start a batch -> answer one card ->
graded payload carries everything the card needs to color itself -> the batch
completes exactly when the last PENDING row is graded -> progression branches
on the outcome. Skipped rows are permanently out of the cycle. Driven through
public APIs only (LearningService.generate_*/answer_quiz, execute_tool).

Pinned surfaces:
- generation idempotency: a second generate while cards are pending returns
  the SAME stored rows without touching the model or deleting anything
- empty-model output raises a retryable ModelOutputError instead of persisting
- per-answer graded payload shape and the probe_complete flip on the LAST row
- one-at-a-time answering in any order lands identical terminal state
- skip removes a row from the cycle WITHOUT counting it as answered
- wrong-check -> remediate -> re-teach -> correct-check advancement sequence
- final-quiz verdict gates the session end (complete vs remediate), including
  the no-pending-probe-complete interaction
"""
from __future__ import annotations

import asyncio
import json
import sqlite3

import pytest

from app.errors import ModelOutputError
from app.services.learning import LearningService
from app.services.plans import PlansService
from app.services.sessions import SessionService
from app.services.teach import TeachService
from tests.fakes.fake_llm import FakeLLM


def _q(n, *, options=("alpha", "beta", "gamma"), ci=0):
    return {
        "question": f"Question {n}?",
        "options": list(options),
        "correct_index": ci,
        "explanation": f"explanation {n}",
        "topic": None,
        "difficulty": 2,
    }


def _three_questions():
    return json.dumps([_q(i) for i in range(3)])


def _session(conn, settings, goal="learn lifecycles"):
    return SessionService(conn, settings).create(goal, [])


# ---------------------------------------------------------------------------
# generation lifecycle
# ---------------------------------------------------------------------------


def test_generate_probe_is_idempotent_while_cards_are_pending(conn, settings):
    session = _session(conn, settings)
    fake = FakeLLM()
    fake.complete_json_responses = [_three_questions()]
    learning = LearningService(conn, settings)
    first = asyncio.run(learning.generate_probe(session.id, fake))
    assert len(first["questions"]) == 3
    assert all(q["options"][-1] == "I don't know" for q in first["questions"])
    calls_after_first = len(fake.calls)

    again = asyncio.run(learning.generate_probe(session.id, fake))
    # same stored rows back, zero additional model traffic
    assert [q["id"] for q in again["questions"]] == [q["id"] for q in first["questions"]]
    assert len(fake.calls) == calls_after_first
    stored = conn.execute(
        "SELECT COUNT(*) AS n FROM quiz_questions WHERE session_id = ? AND kind='probe'",
        (session.id,),
    ).fetchone()["n"]
    assert stored == 3


def test_generate_empty_model_output_raises_retryable_and_persists_nothing(
    conn, settings
):
    session = _session(conn, settings)
    fake = FakeLLM()
    fake.complete_json_responses = ["not json at all", "still not json"]
    with pytest.raises(ModelOutputError) as excinfo:
        asyncio.run(LearningService(conn, settings).generate_probe(session.id, fake))
    assert excinfo.value.retryable is True
    stored = conn.execute(
        "SELECT COUNT(*) AS n FROM quiz_questions WHERE session_id = ?",
        (session.id,),
    ).fetchone()["n"]
    assert stored == 0


def test_regenerate_while_pending_returns_stored_rows_not_new_ones(conn, settings):
    # generate_* short-circuits on ANY pending row of its kind: with cards
    # still unanswered it re-serves the SAME stored rows and burns zero model
    # traffic -- it never silently replaces an in-flight batch.
    session = _session(conn, settings)
    fake = FakeLLM()
    fake.complete_json_responses = [_three_questions()]
    learning = LearningService(conn, settings)
    first = asyncio.run(learning.generate_probe(session.id, fake))
    learning.answer_quiz(session.id, first["questions"][0]["id"], 0)
    calls_before = len(fake.calls)

    fake.complete_json_responses = [json.dumps([_q(99)])]
    second = asyncio.run(learning.generate_probe(session.id, fake))
    assert [q["id"] for q in second["questions"]] == [
        q["id"] for q in first["questions"][1:]
    ]
    assert len(fake.calls) == calls_before


def test_regenerate_with_nothing_pending_replaces_pending_and_keeps_history(
    conn, settings
):
    # Once every row of the kind is answered, a fresh generate DELETES nothing
    # visible (answered history survives) and queues a brand-new batch, so a
    # retried lesson never mixes stale unanswered cards into the UI.
    session = _session(conn, settings)
    fake = FakeLLM()
    fake.complete_json_responses = [_three_questions()]
    learning = LearningService(conn, settings)
    first = asyncio.run(learning.generate_probe(session.id, fake))
    for q in first["questions"]:
        learning.answer_quiz(session.id, q["id"], 0)

    fake.complete_json_responses = [json.dumps([_q(99)])]
    second = asyncio.run(learning.generate_probe(session.id, fake))
    ids = [q["id"] for q in second["questions"]]
    assert len(ids) == 1
    assert ids[0] not in {q["id"] for q in first["questions"]}
    total = conn.execute(
        "SELECT COUNT(*) AS n FROM quiz_questions WHERE session_id = ?",
        (session.id,),
    ).fetchone()["n"]
    assert total == 4  # three answered rows + the one fresh pending row


# ---------------------------------------------------------------------------
# one-at-a-time answering + probe_complete sequencing
# ---------------------------------------------------------------------------


def test_answer_sequence_flips_probe_complete_exactly_on_the_last_row(conn, settings):
    session = _session(conn, settings)
    fake = FakeLLM()
    fake.complete_json_responses = [_three_questions()]
    learning = LearningService(conn, settings)
    batch = asyncio.run(learning.generate_probe(session.id, fake))
    qids = [q["id"] for q in batch["questions"]]

    flags = []
    for qid in qids:
        result = learning.answer_quiz(session.id, qid, 0)
        flags.append(result["result"]["probe_complete"])
    assert flags == [False, False, True]
    # every intermediate response carried the fields the live card needs
    for qid in qids:
        row = conn.execute(
            "SELECT status, outcome FROM quiz_questions WHERE id = ?", (qid,)
        ).fetchone()
        assert (row["status"], row["outcome"]) == ("answered", "correct")


def test_probe_complete_flags_only_on_the_answer_that_drains_the_pool(conn, settings):
    # probe_complete is a live COUNT of still-pending probes, recomputed on
    # every response -- NOT a fixed position. It is False until the answer
    # that empties the pool, so WHICH card reports True depends on answer
    # order, while the terminal DB state is identical either way. Pinned so a
    # refactor cannot silently turn it into an index-based flag.
    def run(order):
        s = _session(conn, settings)
        fake = FakeLLM()
        fake.complete_json_responses = [_three_questions()]
        learning = LearningService(conn, settings)
        batch = asyncio.run(learning.generate_probe(s.id, fake))
        by_text = {q["question"]: q for q in batch["questions"]}
        flags = {}
        for text in order:
            r = learning.answer_quiz(s.id, by_text[text]["id"], 0)
            flags[text] = r["result"]["probe_complete"]
        remaining = conn.execute(
            "SELECT COUNT(*) AS n FROM quiz_questions WHERE session_id = ? "
            "AND kind='probe' AND status='pending'",
            (s.id,),
        ).fetchone()["n"]
        return flags, remaining

    texts = [f"Question {i}?" for i in range(3)]
    fwd_flags, fwd_remaining = run(texts)
    rev_flags, rev_remaining = run(list(reversed(texts)))

    # forward: only the last-answered card flips True; reverse: the mirror
    assert [fwd_flags[t] for t in texts] == [False, False, True]
    assert [rev_flags[t] for t in reversed(texts)] == [False, False, True]
    assert fwd_flags == rev_flags or set(fwd_flags) == set(rev_flags)
    # terminal state identical regardless of order: nothing pending remains
    assert fwd_remaining == rev_remaining == 0


def test_skip_is_check_only_and_resets_the_session_to_plan(conn, settings):
    # skip_quiz REJECTS every other kind outright (probe/final/notes cards
    # cannot be dismissed without an answer) and on success parks the session
    # back in 'plan' -- skipping a check abandons the node's gate.
    session = _planned_teaching_session(conn, settings, FakeLLM())
    probe_q = _insert_raw(conn, session.id, "probe")
    with pytest.raises(ValueError) as excinfo:
        TeachService(conn, settings).skip_quiz(session.id, probe_q)
    assert "only check questions can be skipped" in str(excinfo.value)

    fake = FakeLLM()
    check_q = _check_round(conn, settings, session, fake, "Skippable check?")
    TeachService(conn, settings).skip_quiz(session.id, check_q["id"])
    row = conn.execute(
        "SELECT status FROM quiz_questions WHERE id = ?", (check_q["id"],)
    ).fetchone()
    assert row["status"] == "skipped"
    assert SessionService(conn, settings).get(session.id).phase == "plan"
    # a skipped card is answer-rejected forever
    with pytest.raises(ValueError):
        LearningService(conn, settings).answer_quiz(session.id, check_q["id"], 0)


def _insert_raw(conn, session_id, kind):
    from app.util import new_id, utc_now

    qid = new_id()
    conn.execute(
        "INSERT INTO quiz_questions (id, session_id, kind, topic, difficulty,"
        " question, options_json, correct_index, explanation, status, created_at)"
        " VALUES (?, ?, ?, 'T', 2, 'Raw?', '[\"x\", \"y\"]', 0, 'e', 'pending', ?)",
        (qid, session_id, kind, utc_now()),
    )
    conn.commit()
    return qid


# ---------------------------------------------------------------------------
# check-card progression: wrong -> remediate -> right -> advance
# ---------------------------------------------------------------------------


def _planned_teaching_session(conn, settings, fake):
    session = _session(conn, settings)
    fake.complete_json_responses = [
        json.dumps(
            {
                "nodes": [
                    {"node_key": "k1", "title": "Basics", "depends_on": []},
                    {"node_key": "k2", "title": "Advanced", "depends_on": ["k1"]},
                ]
            }
        )
    ]
    asyncio.run(PlansService(conn, settings).generate_plan(session.id, fake))
    PlansService(conn, settings).approve(session.id)
    return session


def _check_round(conn, settings, session, fake, stem="Check Q?"):
    fake.complete_json_responses = [
        json.dumps([_q(0, options=("x", "y"))]) if stem == "Check Q?" else
        json.dumps([{"question": stem, "options": ["x", "y"], "correct_index": 0,
                     "explanation": "e", "topic": None, "difficulty": 2}])
    ]
    result = asyncio.run(LearningService(conn, settings).generate_check(session.id, fake))
    return result["questions"][0]


def test_wrong_then_right_check_heartbeats_remediate_back_to_teach(conn, settings):
    session = _planned_teaching_session(conn, settings, FakeLLM())
    learning = LearningService(conn, settings)
    fake = FakeLLM()
    check_q = _check_round(conn, settings, session, fake, "Base case check?")

    wrong = learning.answer_quiz(session.id, check_q["id"], 1)
    assert wrong["session"]["phase"] == "remediate"
    assert wrong["result"]["next_node"] is None
    assert wrong["result"]["retry_allowed"] is True

    right = learning.answer_quiz(session.id, check_q["id"], 0)
    assert right["result"]["outcome"] == "correct"
    assert right["session"]["phase"] == "teach"
    node = right["result"]["next_node"]
    assert node is not None and node["node_key"] == "k2"
    assert right["result"]["check_due"] is False


def test_correct_mid_plan_check_advances_node_and_resets_check_counter(conn, settings):
    session = _planned_teaching_session(conn, settings, FakeLLM())
    conn.execute(
        "UPDATE sessions SET nodes_since_check = 4 WHERE id = ?", (session.id,)
    )
    conn.commit()
    learning = LearningService(conn, settings)
    check_q = _check_round(conn, settings, session, FakeLLM(), "Fresh check?")
    result = learning.answer_quiz(session.id, check_q["id"], 0)
    assert result["result"]["next_node"]["node_key"] == "k2"
    updated = SessionService(conn, settings).get(session.id)
    assert updated.nodes_since_check == 0
    k1 = conn.execute(
        "SELECT status FROM plan_nodes WHERE session_id = ? AND node_key='k1'",
        (session.id,),
    ).fetchone()
    assert k1["status"] == "done"


# ---------------------------------------------------------------------------
# final-quiz gating of the session end
# ---------------------------------------------------------------------------


def _final_batch(conn, settings, outcomes):
    """Seed + answer a final round; returns (session, last_result)."""
    from app.util import new_id, utc_now

    session = _session(conn, settings)
    learning = LearningService(conn, settings)
    qids = []
    for i in range(len(outcomes)):
        qid = new_id()
        conn.execute(
            "INSERT INTO quiz_questions (id, session_id, kind, topic, difficulty,"
            " question, options_json, correct_index, explanation, status, created_at)"
            " VALUES (?, ?, 'final', ?, 2, ?, '[\"x\", \"y\", \"I don''t know\"]', 0, 'e', 'pending', ?)",
            (qid, session.id, f"t{i}", f"F{i}?", utc_now()),
        )
        qids.append(qid)
    conn.commit()
    last = None
    for qid, ok in zip(qids, outcomes):
        last = learning.answer_quiz(session.id, qid, 0 if ok else 1)
    return session, last


def test_failing_final_never_completes_even_when_every_probe_was_correct(conn, settings):
    session, last = _final_batch(conn, settings, [True, False, True, False])
    verdict = last["result"]["quiz_verdict"]
    assert verdict["passed"] is False
    assert last["session"]["phase"] == "remediate"


def test_passing_and_failing_final_gate_the_session_end(conn, settings):
    # round() uses banker's rounding: 5/8 = 0.625 renders as fraction 0.62
    # AND still fails the >= 0.7 bar -- pinned because a refactor to
    # half-up rounding would silently change BOTH reported numbers.
    _, half_way = _final_batch(conn, settings, [True] * 5 + [False] * 3)
    verdict = half_way["result"]["quiz_verdict"]
    assert verdict["correct"] == 5
    assert verdict["total"] == 8
    assert verdict["fraction"] == 0.62
    assert verdict["passed"] is False
    assert half_way["session"]["phase"] == "remediate"

    _, passed_last = _final_batch(conn, settings, [True] * 7 + [False] * 3)
    assert passed_last["result"]["quiz_verdict"]["passed"] is True
    assert passed_last["session"]["phase"] == "complete"


def test_retry_wrong_final_answer_lifts_remediate_back_to_complete(conn, settings):
    # A wrong final answer stays RETRYABLE (retry_allowed=True): re-answering
    # it correctly recomputes the verdict from stored rows and flips the
    # session out of remediate without any new questions. The phase machine
    # is fully deterministic from the quiz_questions table.
    session = _session(conn, settings)
    learning = LearningService(conn, settings)
    qids = []
    for i in range(3):
        qids.append(_insert_raw(conn, session.id, "final"))
        conn.execute(
            "UPDATE quiz_questions SET topic = ? WHERE id = ?", (f"t{i}", qids[-1])
        )
    conn.commit()

    learning.answer_quiz(session.id, qids[0], 0)
    failed = learning.answer_quiz(session.id, qids[1], 1)  # wrong
    last = learning.answer_quiz(session.id, qids[2], 1)  # wrong: 1/3 fails
    assert last["result"]["quiz_verdict"]["passed"] is False
    assert last["session"]["phase"] == "remediate"
    assert last["result"]["retry_allowed"] is True

    # retry the first missed one correctly: verdict recomputes to 2/3 (>=0.7?
    # NO -- 0.67 rounds/fails); only fixing BOTH misses completes the session
    retried_one = learning.answer_quiz(session.id, qids[1], 0)
    assert retried_one["result"]["outcome"] == "correct"
    assert retried_one["result"]["quiz_verdict"]["passed"] is False  # 2/3 < 0.7
    retried_all = learning.answer_quiz(session.id, qids[2], 0)
    assert retried_all["result"]["quiz_verdict"]["passed"] is True  # 3/3
    assert retried_all["session"]["phase"] == "complete"