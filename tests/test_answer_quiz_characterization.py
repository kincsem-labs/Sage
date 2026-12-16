"""Characterization tests for the LearningService.answer_quiz state machine.

Commissioned as refactor-map item R-03: these tests pin CURRENT behavior of
the highest-branch production surface (answer_quiz, learning.py) BEFORE the
turn.py decomposition (R-05) and learning.py restructuring (R-01/R-07) land,
so those refactors can be proven behavior-neutral. Every assertion here is a
contract snapshot, not an endorsement: where current behavior is broken the
test is marked "KNOWN ISSUE (manager triages)" and pins the broken output
verbatim. Driven through the public service APIs only (answer_quiz,
execute_tool("grade_answer"), review/mastery queries), never internals.

Coverage map:
- grading outcomes (correct/incorrect/idk), user_choice encoding, retries
- idempotent replays and the already-answered-correct rejection
- compare-and-set race path (concurrent writer lands between SELECT and UPDATE)
- FSRS review-card side effects (create/reschedule, lapses, due windows)
- final-quiz verdict boundary (exactly 0.7 passes, below remediates)
- latency coercion and the created_at->answered_at fallback
- grade-id resolution quirks (ordinals, prefixes, all-digit disambiguation)
- check-kind phase transitions incl. the last-node -> final_quiz route
"""
from __future__ import annotations

import asyncio
import json
import sqlite3

import pytest

from app.errors import NotFoundError
from app.llm.tools import execute_tool
from app.services import mastery, review as review_service
from app.services.learning import FINAL_QUIZ_PASS_FRACTION, LearningService
from app.services.sessions import SessionService
from app.services.sessions.turn import ToolContext
from app.util import new_id, utc_now
from tests.fakes.fake_llm import FakeLLM


def _options(*texts):
    """Mirror _insert_question: the server appends the IDK option."""
    return list(texts) + ["I don't know"]


def _insert_question(
    conn,
    session_id,
    kind,
    *,
    question_id=None,
    topic="topic-x",
    text="What is it?",
    options=("alpha", "beta", "gamma"),
    correct_index=0,
    explanation="because",
    status="pending",
    created_at=None,
):
    qid = question_id or new_id()
    conn.execute(
        "INSERT INTO quiz_questions (id, session_id, kind, topic, difficulty,"
        " question, options_json, correct_index, explanation, status, created_at)"
        " VALUES (?, ?, ?, ?, 2, ?, ?, ?, ?, ?, ?)",
        (
            qid,
            session_id,
            kind,
            topic,
            text,
            json.dumps(_options(*options)),
            correct_index,
            explanation,
            status,
            created_at or utc_now(),
        ),
    )
    conn.commit()
    return qid


def _session(conn, settings, goal="learn characterization"):
    return SessionService(conn, settings).create(goal, [])


# ---------------------------------------------------------------------------
# grading outcomes and replay semantics
# ---------------------------------------------------------------------------


def test_correct_answer_stores_choice_zero_and_allows_no_retry(conn, settings):
    session = _session(conn, settings)
    qid = _insert_question(conn, session.id, "probe", correct_index=1)
    result = LearningService(conn, settings).answer_quiz(session.id, qid, 1)
    assert result["result"]["outcome"] == "correct"
    assert result["result"]["retry_allowed"] is False
    assert result["result"]["correct_index"] == 1
    row = conn.execute(
        "SELECT status, user_choice, outcome FROM quiz_questions WHERE id = ?",
        (qid,),
    ).fetchone()
    assert (row["status"], row["user_choice"], row["outcome"]) == (
        "answered",
        1,
        "correct",
    )


def test_incorrect_answer_marks_retry_allowed(conn, settings):
    session = _session(conn, settings)
    qid = _insert_question(conn, session.id, "probe", correct_index=0)
    result = LearningService(conn, settings).answer_quiz(session.id, qid, 2)
    assert result["result"]["outcome"] == "incorrect"
    assert result["result"]["retry_allowed"] is True


def test_idk_flag_encodes_user_choice_minus_one(conn, settings):
    session = _session(conn, settings)
    qid = _insert_question(conn, session.id, "probe", correct_index=0)
    result = LearningService(conn, settings).answer_quiz(session.id, qid, idk=True)
    assert result["result"]["outcome"] == "idk"
    assert result["result"]["retry_allowed"] is True
    row = conn.execute(
        "SELECT user_choice, outcome FROM quiz_questions WHERE id = ?", (qid,)
    ).fetchone()
    assert (row["user_choice"], row["outcome"]) == (-1, "idk")


def test_selecting_the_trailing_idk_option_grades_idk_without_the_flag(conn, settings):
    # The server appends "I don't know" as the LAST option; picking that
    # index grades idk even when the caller never sets idk=True.
    session = _session(conn, settings)
    qid = _insert_question(conn, session.id, "probe", correct_index=0)
    result = LearningService(conn, settings).answer_quiz(session.id, qid, 3)
    assert result["result"]["outcome"] == "idk"
    row = conn.execute(
        "SELECT user_choice FROM quiz_questions WHERE id = ?", (qid,)
    ).fetchone()
    assert row["user_choice"] == -1


def test_replay_same_correct_choice_is_idempotent(conn, settings):
    session = _session(conn, settings)
    qid = _insert_question(conn, session.id, "probe", correct_index=0)
    service = LearningService(conn, settings)
    first = service.answer_quiz(session.id, qid, 0, latency_ms=500)
    second = service.answer_quiz(session.id, qid, 0, latency_ms=500)
    assert second["result"]["outcome"] == first["result"]["outcome"] == "correct"
    evidence = conn.execute(
        "SELECT evidence_json FROM mastery_topics WHERE session_id = ?",
        (session.id,),
    ).fetchone()
    assert len(json.loads(evidence["evidence_json"])) == 1
    cards = conn.execute(
        "SELECT COUNT(*) AS n, SUM(reps) AS reps FROM review_cards WHERE session_id = ?",
        (session.id,),
    ).fetchone()
    assert cards["n"] == 1 and cards["reps"] == 1


def test_replay_same_wrong_choice_returns_stored_outcome_without_recording(conn, settings):
    session = _session(conn, settings)
    qid = _insert_question(conn, session.id, "probe", correct_index=0)
    service = LearningService(conn, settings)
    first = service.answer_quiz(session.id, qid, 2)
    second = service.answer_quiz(session.id, qid, 2)
    assert first["result"]["outcome"] == second["result"]["outcome"] == "incorrect"
    evidence = conn.execute(
        "SELECT evidence_json FROM mastery_topics WHERE session_id = ?",
        (session.id,),
    ).fetchone()
    assert len(json.loads(evidence["evidence_json"])) == 1


def test_retry_after_wrong_with_different_choice_records_second_evidence(conn, settings):
    # answered-wrong + a NEW choice falls through to the compare-and-set
    # update: the retry re-grades and reschedules the same review card.
    session = _session(conn, settings)
    qid = _insert_question(conn, session.id, "probe", correct_index=0)
    service = LearningService(conn, settings)
    service.answer_quiz(session.id, qid, 2)
    second = service.answer_quiz(session.id, qid, 0)
    assert second["result"]["outcome"] == "correct"
    evidence = conn.execute(
        "SELECT evidence_json FROM mastery_topics WHERE session_id = ?",
        (session.id,),
    ).fetchone()
    assert len(json.loads(evidence["evidence_json"])) == 2
    card = conn.execute(
        "SELECT reps, lapses FROM review_cards WHERE session_id = ?",
        (session.id,),
    ).fetchone()
    assert (card["reps"], card["lapses"]) == (2, 1)


def test_answer_already_correct_question_with_different_choice_rejected(conn, settings):
    session = _session(conn, settings)
    qid = _insert_question(conn, session.id, "probe", correct_index=0)
    service = LearningService(conn, settings)
    service.answer_quiz(session.id, qid, 0)
    with pytest.raises(ValueError) as excinfo:
        service.answer_quiz(session.id, qid, 1)
    assert "already answered correctly" in str(excinfo.value)


def test_unknown_question_raises_not_found(conn, settings):
    session = _session(conn, settings)
    with pytest.raises(NotFoundError):
        LearningService(conn, settings).answer_quiz(session.id, "nope", 0)


def test_question_from_another_session_raises_not_found(conn, settings):
    other = _session(conn, settings, goal="other session")
    qid = _insert_question(conn, other.id, "probe", correct_index=0)
    session = _session(conn, settings)
    with pytest.raises(NotFoundError):
        LearningService(conn, settings).answer_quiz(session.id, qid, 0)


def test_invalid_confidence_rejected_before_any_write(conn, settings):
    session = _session(conn, settings)
    qid = _insert_question(conn, session.id, "probe", correct_index=0)
    with pytest.raises(ValueError) as excinfo:
        LearningService(conn, settings).answer_quiz(
            session.id, qid, 0, confidence="very sure"
        )
    assert "confidence must be one of" in str(excinfo.value)
    row = conn.execute(
        "SELECT status FROM quiz_questions WHERE id = ?", (qid,)
    ).fetchone()
    assert row["status"] == "pending"


def test_unanswerable_kind_rejected(conn, settings):
    session = _session(conn, settings)
    qid = _insert_question(conn, session.id, "survey", correct_index=0)
    with pytest.raises(ValueError) as excinfo:
        LearningService(conn, settings).answer_quiz(session.id, qid, 0)
    assert "cannot be answered" in str(excinfo.value)


def test_missing_choice_index_rejected_but_idk_does_not_need_one(conn, settings):
    session = _session(conn, settings)
    qid = _insert_question(conn, session.id, "probe", correct_index=0)
    service = LearningService(conn, settings)
    with pytest.raises(ValueError):
        service.answer_quiz(session.id, qid, None)
    # idk=True needs no choice_index at all
    result = service.answer_quiz(session.id, qid, None, idk=True)
    assert result["result"]["outcome"] == "idk"


def test_out_of_range_choice_rejected(conn, settings):
    session = _session(conn, settings)
    qid = _insert_question(conn, session.id, "probe", correct_index=0)
    with pytest.raises(ValueError):
        LearningService(conn, settings).answer_quiz(session.id, qid, 99)


# ---------------------------------------------------------------------------
# compare-and-set race path
# ---------------------------------------------------------------------------


class _RacingConnection:
    """Connection proxy letting a rival writer win the compare-and-set race.

    Between answer_quiz's SELECT and its guarded UPDATE, a competing writer
    (simulated here on a second connection to the same DB file) marks the
    question answered. The CAS then matches zero rows and the loser must
    re-read and return the winner's response instead of clobbering it.
    """

    def __init__(self, conn, rival_db_path):
        self._conn = conn
        self._rival_path = str(rival_db_path)
        self.rival_applied = False

    def execute(self, sql, params=()):
        flat = tuple(params)
        if (
            not self.rival_applied
            and len(flat) >= 6
            and "SET status = 'answered'" in " ".join(sql.split())
        ):
            rival = sqlite3.connect(self._rival_path)
            rival.execute(
                "UPDATE quiz_questions SET status = 'answered', user_choice = 0,"
                " outcome = 'correct', answered_at = ? WHERE id = ?",
                (utc_now(), params[5]),
            )
            rival.commit()
            rival.close()
            self.rival_applied = True
        return self._conn.execute(sql, params)

    def __getattr__(self, name):
        return getattr(self._conn, name)


def test_compare_and_set_loses_race_returns_winner_state(conn, settings):
    session = _session(conn, settings)
    qid = _insert_question(conn, session.id, "probe", correct_index=0)
    racing = _RacingConnection(conn, settings.db_path)
    service = LearningService(racing, settings)
    # The loser tries choice 2; the rival lands choice 0 (correct) first.
    result = service.answer_quiz(session.id, qid, 2)
    assert racing.rival_applied is True
    assert result["result"]["outcome"] == "correct"
    assert result["result"]["question_id"] == qid
    row = conn.execute(
        "SELECT user_choice, outcome FROM quiz_questions WHERE id = ?", (qid,)
    ).fetchone()
    # the loser's write is discarded entirely
    assert (row["user_choice"], row["outcome"]) == (0, "correct")
    # and the loser recorded no mastery evidence of its own
    evidence = conn.execute(
        "SELECT COUNT(*) AS n FROM mastery_topics WHERE session_id = ?",
        (session.id,),
    ).fetchone()
    assert evidence["n"] == 0


# ---------------------------------------------------------------------------
# FSRS review-card side effects
# ---------------------------------------------------------------------------


def test_correct_fast_answer_creates_card_scheduled_out(conn, settings):
    session = _session(conn, settings)
    qid = _insert_question(conn, session.id, "check", topic="Alpha", correct_index=0)
    SessionService(conn, settings).set_phase(session.id, "check")
    LearningService(conn, settings).answer_quiz(session.id, qid, 0, latency_ms=1000)
    card = conn.execute(
        "SELECT topic, reps, lapses FROM review_cards WHERE session_id = ?",
        (session.id,),
    ).fetchone()
    assert card["topic"] == "alpha"  # topic normalized lowercase
    assert (card["reps"], card["lapses"]) == (1, 0)
    # a Good-rated fresh card schedules days out: not due within the grace window
    assert review_service.due_cards(conn, session.id) == []


def test_incorrect_answer_card_is_due_again_immediately(conn, settings):
    session = _session(conn, settings)
    qid = _insert_question(conn, session.id, "check", topic="Beta", correct_index=0)
    SessionService(conn, settings).set_phase(session.id, "check")
    LearningService(conn, settings).answer_quiz(session.id, qid, 2, latency_ms=1000)
    due = review_service.due_cards(conn, session.id)
    assert len(due) == 1
    assert due[0]["question_id"] == qid
    assert due[0]["lapses"] == 1
    card = conn.execute(
        "SELECT reps FROM review_cards WHERE session_id = ?", (session.id,)
    ).fetchone()
    assert card["reps"] == 1


def test_review_registration_failure_never_blocks_grading(conn, settings, monkeypatch):
    session = _session(conn, settings)
    qid = _insert_question(conn, session.id, "probe", correct_index=0)

    def boom(*args, **kwargs):
        raise RuntimeError("fsrs exploded")

    monkeypatch.setattr(review_service, "register_card", boom)
    result = LearningService(conn, settings).answer_quiz(session.id, qid, 0)
    # grading still lands; only the (best-effort) card is skipped
    assert result["result"]["outcome"] == "correct"
    row = conn.execute(
        "SELECT status FROM quiz_questions WHERE id = ?", (qid,)
    ).fetchone()
    assert row["status"] == "answered"


# ---------------------------------------------------------------------------
# final-quiz verdict boundary
# ---------------------------------------------------------------------------


def _final_round(conn, settings, outcomes):
    """Seed N final questions and grade them; returns the last result.

    outcomes is a list of booleans (True = answer correctly).
    """
    session = _session(conn, settings)
    service = LearningService(conn, settings)
    qids = []
    for index, _ in enumerate(outcomes):
        qids.append(
            _insert_question(
                conn,
                session.id,
                "final",
                topic=f"t{index}",
                text=f"Q{index}?",
                correct_index=0,
            )
        )
    last = None
    for qid, correct in zip(qids, outcomes):
        last = service.answer_quiz(session.id, qid, 0 if correct else 1)
    return session, last


def test_final_verdict_exactly_at_pass_fraction_passes_and_completes(conn, settings):
    # 7/10 == 0.7 exactly: the bar is >=, so this PASSES.
    session, last = _final_round(conn, settings, [True] * 7 + [False] * 3)
    verdict = last["result"]["quiz_verdict"]
    assert verdict == {
        "passed": True,
        "correct": 7,
        "total": 10,
        "fraction": round(FINAL_QUIZ_PASS_FRACTION, 2),
        "weak_topics": ["t7", "t8", "t9"],
    }
    assert last["session"]["phase"] == "complete"


def test_final_verdict_just_below_pass_fraction_remediates(conn, settings):
    session, last = _final_round(conn, settings, [True] * 6 + [False] * 4)
    verdict = last["result"]["quiz_verdict"]
    assert verdict["passed"] is False
    assert verdict["fraction"] == 0.6
    assert verdict["weak_topics"] == ["t6", "t7", "t8", "t9"]
    assert last["session"]["phase"] == "remediate"


def test_final_verdict_absent_until_last_final_answer_lands(conn, settings):
    # fresh session: the verdict only fires once EVERY final answer has landed
    session = _session(conn, settings)
    service = LearningService(conn, settings)
    qids = [
        _insert_question(conn, session.id, "final", topic=f"u{i}", text=f"U{i}?")
        for i in range(3)
    ]
    first = service.answer_quiz(session.id, qids[0], 0)
    assert "quiz_verdict" not in first["result"]
    second = service.answer_quiz(session.id, qids[1], 1)
    assert "quiz_verdict" not in second["result"]
    third = service.answer_quiz(session.id, qids[2], 0)
    assert third["result"]["quiz_verdict"]["total"] == 3


def test_final_verdict_with_mixed_null_and_string_topics_filters_null(
    conn, settings
):
    """FIXED (was a KNOWN ISSUE pinned in R-03 characterization): a NULL
    final-quiz topic no longer crashes the verdict.

    A final question whose topic is NULL (the model may return topic:null and
    _insert_question stores it verbatim) used to sort against string topics
    in _answer_response: ``sorted({None, "alpha"})`` raised TypeError, which
    the answer endpoint does not catch (only ValueError), so the learner got
    a 500 and the session phase never advanced past final_quiz. The verdict
    now filters non-str topics before sorting; the NULL row drops out of
    weak_topics and the verdict renders normally.
    """
    session = _session(conn, settings)
    service = LearningService(conn, settings)
    q_null = _insert_question(
        conn, session.id, "final", topic=None, text="Null topic?"
    )
    q_str = _insert_question(conn, session.id, "final", topic="alpha", text="Str?")
    service.answer_quiz(session.id, q_null, 1)  # wrong, NULL topic
    last = service.answer_quiz(session.id, q_str, 1)  # wrong + last
    verdict = last["result"]["quiz_verdict"]
    assert verdict == {
        "passed": False,
        "correct": 0,
        "total": 2,
        "fraction": 0.0,
        "weak_topics": ["alpha"],  # the NULL topic is filtered, not sorted
    }
    assert last["session"]["phase"] == "remediate"


def test_final_verdict_idk_and_correct_mix_null_topic_out_of_weak(conn, settings):
    # direct unit pin: incorrect + idk string topics collect into weak;
    # a NULL-topic incorrect row contributes nothing; correct rows never do.
    session = _session(conn, settings)
    service = LearningService(conn, settings)
    q_ids = [
        _insert_question(conn, session.id, "final", topic="keep", text="K?"),
        _insert_question(conn, session.id, "final", topic=None, text="N?"),
        _insert_question(conn, session.id, "final", topic="also", text="A?"),
        _insert_question(conn, session.id, "final", topic="right", text="R?"),
    ]
    service.answer_quiz(session.id, q_ids[0], 1)  # incorrect -> weak "keep"
    service.answer_quiz(session.id, q_ids[1], 1)  # incorrect, NULL -> dropped
    service.answer_quiz(session.id, q_ids[2], idk=True)  # idk -> weak "also"
    last = service.answer_quiz(session.id, q_ids[3], 0)  # correct
    verdict = last["result"]["quiz_verdict"]
    assert verdict["weak_topics"] == ["also", "keep"]
    assert verdict["total"] == 4
    assert last["session"]["phase"] == "remediate"  # 1/4 fails the bar


def test_final_verdict_all_null_topics_renders_empty_weak(conn, settings):
    # every final topic NULL: the verdict must still render so the phase can
    # advance (pre-fix this produced weak_topics [None]; it must be [])
    session = _session(conn, settings)
    service = LearningService(conn, settings)
    qids = [
        _insert_question(conn, session.id, "final", topic=None, text=f"N{i}?")
        for i in range(2)
    ]
    last = None
    for qid in qids:
        last = service.answer_quiz(session.id, qid, 1)
    verdict = last["result"]["quiz_verdict"]
    assert verdict["weak_topics"] == []
    assert verdict["passed"] is False
    assert last["session"]["phase"] == "remediate"


# ---------------------------------------------------------------------------
# latency coercion and the timestamp-gap fallback
# ---------------------------------------------------------------------------


@pytest.mark.parametrize(
    "supplied,expected_stored",
    [
        (1234, 1234),
        (0, 0),
        (3_599_999, 3_599_999),
    ],
)
def test_explicit_latency_within_range_is_stored_verbatim(conn, settings, supplied, expected_stored):
    session = _session(conn, settings)
    qid = _insert_question(conn, session.id, "probe", correct_index=0)
    LearningService(conn, settings).answer_quiz(session.id, qid, 0, latency_ms=supplied)
    row = conn.execute(
        "SELECT latency_ms FROM quiz_questions WHERE id = ?", (qid,)
    ).fetchone()
    assert row["latency_ms"] == expected_stored


@pytest.mark.parametrize("supplied", [-1, 3_600_000, "garbage", None])
def test_out_of_range_or_garbage_latency_falls_back_to_timestamp_gap(conn, settings, supplied):
    # created_at is 10 minutes in the past, so the fallback gap is ~600000ms;
    # a coerced-away value must NOT be what lands in the column.
    from datetime import datetime, timedelta, timezone

    past = (
        datetime.now(timezone.utc) - timedelta(minutes=10)
    ).isoformat(timespec="milliseconds").replace("+00:00", "Z")
    session = _session(conn, settings)
    qid = _insert_question(conn, session.id, "probe", correct_index=0, created_at=past)
    LearningService(conn, settings).answer_quiz(session.id, qid, 0, latency_ms=supplied)
    row = conn.execute(
        "SELECT latency_ms FROM quiz_questions WHERE id = ?", (qid,)
    ).fetchone()
    assert row["latency_ms"] is not None and row["latency_ms"] >= 599_000


# ---------------------------------------------------------------------------
# grade-id resolution quirks (via the grade_answer tool, the model-facing
# surface where truncated/ordinal ids actually arrive)
# ---------------------------------------------------------------------------


def _tool_context(conn, settings, session):
    return ToolContext(
        settings=settings,
        session_dict=session.model_dump(),
        chunks=[],
        mastery_summary="",
        mode="grounded",
        llm=FakeLLM(),
        conn=conn,
        session_id=session.id,
    )


def _crafted_ids_session(conn, settings):
    session = _session(conn, settings)
    id_a = "1234aaaa" + "0" * 24
    id_b = "1234bbbb" + "1" * 24
    id_c = "cccc" + "2" * 28
    for qid, text in ((id_a, "QA?"), (id_b, "QB?"), (id_c, "QC?")):
        _insert_question(conn, session.id, "probe", question_id=qid, text=text)
    return session, id_a, id_b, id_c


def test_grade_answer_exact_id_passes_through(conn, settings):
    session, id_a, _, _ = _crafted_ids_session(conn, settings)
    ctx = _tool_context(conn, settings, session)
    result = asyncio.run(
        execute_tool("grade_answer", {"question_id": id_a, "choice_index": 0}, ctx)
    )
    assert result["question_id"] == id_a
    assert result["outcome"] == "correct"


def test_grade_answer_ambiguous_digit_prefix_falls_back_to_ordinal_and_misses(conn, settings):
    # '123' prefixes TWO ids: the unique-prefix branch bails and the ordinal
    # reading (123rd question) is out of range, so the raw id survives and
    # grading reports not_found rather than guessing.
    session, _, _, _ = _crafted_ids_session(conn, settings)
    ctx = _tool_context(conn, settings, session)
    result = asyncio.run(
        execute_tool("grade_answer", {"question_id": "123", "choice_index": 0}, ctx)
    )
    assert result == {"error": "not_found"}


def test_grade_answer_ordinal_counts_only_unskipped_questions(conn, settings):
    session, id_a, id_b, _ = _crafted_ids_session(conn, settings)
    conn.execute(
        "UPDATE quiz_questions SET status = 'skipped' WHERE id = ?", (id_a,)
    )
    conn.commit()
    ctx = _tool_context(conn, settings, session)
    result = asyncio.run(
        execute_tool("grade_answer", {"question_id": "1", "choice_index": 0}, ctx)
    )
    # ordinal 1 skips the skipped row and lands on the second question
    assert result["question_id"] == id_b


def test_grade_answer_ordinal_out_of_range_is_not_found(conn, settings):
    session, _, _, _ = _crafted_ids_session(conn, settings)
    ctx = _tool_context(conn, settings, session)
    result = asyncio.run(
        execute_tool("grade_answer", {"question_id": "9", "choice_index": 0}, ctx)
    )
    assert result == {"error": "not_found"}


def test_grade_answer_short_alpha_prefix_does_not_resolve(conn, settings):
    # prefixes shorter than 4 characters never take the LIKE branch
    session, _, _, _ = _crafted_ids_session(conn, settings)
    ctx = _tool_context(conn, settings, session)
    result = asyncio.run(
        execute_tool("grade_answer", {"question_id": "ccc", "choice_index": 0}, ctx)
    )
    assert result == {"error": "not_found"}


def test_grade_answer_uppercase_prefix_resolves_case_insensitively(conn, settings):
    # SQLite LIKE is ASCII-case-insensitive: an uppercased truncation of the
    # real id still resolves. Pinned as current behavior (a small-model habit).
    session, _, _, id_c = _crafted_ids_session(conn, settings)
    ctx = _tool_context(conn, settings, session)
    result = asyncio.run(
        execute_tool("grade_answer", {"question_id": "CCCC", "choice_index": 0}, ctx)
    )
    assert result["question_id"] == id_c


def test_grade_answer_empty_id_is_not_found(conn, settings):
    session, _, _, _ = _crafted_ids_session(conn, settings)
    ctx = _tool_context(conn, settings, session)
    result = asyncio.run(
        execute_tool("grade_answer", {"question_id": "", "choice_index": 0}, ctx)
    )
    assert result == {"error": "not_found"}


# ---------------------------------------------------------------------------
# check-kind phase transitions
# ---------------------------------------------------------------------------


def test_last_node_check_correct_routes_to_final_quiz_not_complete(conn, settings):
    from app.services.plans import PlansService

    session = _session(conn, settings)
    plans = PlansService(conn, settings)
    fake = FakeLLM()
    fake.complete_json_responses = [
        json.dumps(
            {"nodes": [{"node_key": "k1", "title": "Only Node", "depends_on": []}]}
        )
    ]
    asyncio.run(plans.generate_plan(session.id, fake))
    plans.approve(session.id)
    fake.complete_json_responses = [
        json.dumps(
            [
                {
                    "question": "CheckQ?",
                    "options": ["x", "y"],
                    "correct_index": 0,
                    "explanation": "e",
                    "topic": None,
                    "difficulty": 2,
                }
            ]
        )
    ]
    check = asyncio.run(LearningService(conn, settings).generate_check(session.id, fake))
    qid = check["questions"][0]["id"]
    result = LearningService(conn, settings).answer_quiz(session.id, qid, 0)
    # no further node: the closing quiz fires next, never a bare complete
    assert result["result"]["next_node"] is None
    assert result["result"]["check_due"] is False
    assert result["session"]["phase"] == "final_quiz"


def test_wrong_check_drops_to_remediate_even_from_plan_phase(conn, settings):
    session = _session(conn, settings)
    qid = _insert_question(conn, session.id, "check", correct_index=0)
    SessionService(conn, settings).set_phase(session.id, "plan")
    result = LearningService(conn, settings).answer_quiz(session.id, qid, 2)
    assert result["result"]["outcome"] == "incorrect"
    assert result["session"]["phase"] == "remediate"
    assert result["result"]["retry_allowed"] is True


def test_idk_check_drops_to_remediate(conn, settings):
    session = _session(conn, settings)
    qid = _insert_question(conn, session.id, "check", correct_index=0)
    SessionService(conn, settings).set_phase(session.id, "check")
    result = LearningService(conn, settings).answer_quiz(session.id, qid, idk=True)
    assert result["result"]["outcome"] == "idk"
    assert result["session"]["phase"] == "remediate"


def test_probe_answers_never_move_the_phase(conn, settings):
    session = _session(conn, settings)
    qid = _insert_question(conn, session.id, "probe", correct_index=0)
    SessionService(conn, settings).set_phase(session.id, "probe")
    result = LearningService(conn, settings).answer_quiz(session.id, qid, 0)
    assert result["session"]["phase"] == "probe"
    assert result["result"]["probe_complete"] is True


def test_probe_complete_flips_only_when_no_pending_probes_remain(conn, settings):
    session = _session(conn, settings)
    q1 = _insert_question(conn, session.id, "probe", text="A?", correct_index=0)
    _insert_question(conn, session.id, "probe", text="B?", correct_index=0)
    service = LearningService(conn, settings)
    first = service.answer_quiz(session.id, q1, 0)
    assert first["result"]["probe_complete"] is False