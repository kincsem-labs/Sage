"""Lesson-phase orchestration extracted from turn() (R-06b slice A).

Owns the server-side lesson-progress decisions that used to live inline in
the turn god-generator:

- ``maybe_run_hidden_check`` -- the server-orchestrated Continue flow: clicking
  Continue must NOT surface as a visible user message, so the marker prompt is
  intercepted here and answered with a mid-lesson check card + done, never a
  model call. Plan-phase continues approve the first node before checking it;
  remediate re-checks the SAME node. Returns the events to emit (wire order
  frozen by tests/test_turn_hidden_continue.py: exactly
  [tool_result(check)?, done]) or ``None`` when the phase is not
  interceptable (setup/check fall through to the model loop).
- ``maybe_run_final_quiz`` -- deterministic closing quiz: when the session
  lands in final_quiz with no final questions pending, generate the summative
  round ourselves instead of ending on a bare "complete".
- ``current_phase`` -- fresh phase read (tools may flip phase mid-turn), with
  snapshot fallback when the row vanished.

Import-seam note (deliberate): LearningService/PlansService are imported
INSIDE the functions, not at module level, because a module-level
``progression -> learning -> services.sessions -> turn -> progression`` edge
would close an import cycle. This mirrors the audit's "documented intended
seam" pattern; directionality gets cleaned when the sessions package itself
splits, not by hiding the cycle behind a fake top-level import.

Control-flow contract: every branch here moved VERBATIM from turn.py; the
characterization pins (test_turn_hidden_continue.py wire shape, SSE event
order) must stay green through any edit.
"""

from __future__ import annotations

import sqlite3
from typing import TYPE_CHECKING, Any

if TYPE_CHECKING:
    from app.llm.client import LLMClient


async def maybe_run_hidden_check(
    conn: sqlite3.Connection,
    settings: Any,
    session: Any,
    session_id: str,
    llm: LLMClient,
    client_msg_id: str,
) -> list[dict] | None:
    """Events for an intercepted hidden-continue, or None to fall through.

    Interception condition (unchanged from turn()): session phase is one of
    teach/plan/remediate. Teach/remediate fire the check on the current node;
    plan approves node 1 first (the plan-turn prose already taught it), then
    checks it. Approval failures are swallowed -- a stale approve must not
    strand the learner without their check card.
    """
    if session.phase not in ("teach", "plan", "remediate"):
        return None

    # function-local imports: see module docstring (import-cycle seam)
    from app.services.learning import LearningService
    from app.services.plans import PlansService

    if session.phase == "plan":
        # first continue after the plan: the plan-turn prose
        # already taught node 1, so make it current
        try:
            PlansService(conn, settings).approve(session_id)
        except Exception:
            pass

    learning = LearningService(conn, settings)
    check = await learning.generate_check(session_id, llm)
    check_questions = check.get("questions") or []

    events: list[dict] = []
    if check_questions:
        events.append(
            {
                "type": "tool_result",
                "name": "check",
                "summary": "check question ready",
                "questions": check_questions,
            }
        )
    events.append(
        {
            "type": "done",
            "message_id": None,
            "client_msg_id": client_msg_id,
            "replayed": False,
            "actions": [],
            "web_sources": [],
        }
    )
    return events


async def maybe_run_final_quiz(
    conn: sqlite3.Connection,
    settings: Any,
    session_id: str,
    session: Any,
    llm: LLMClient,
    *,
    ran_tool: bool,
    pending_questions: list[dict],
) -> dict | None:
    """Deterministic final-quiz event, or None.

    Fires only when the model ran no tool this turn, no final-kind question is
    pending, and the CURRENT phase (fresh read -- tools may have flipped it)
    is final_quiz. Generation failure is swallowed: the lesson ends without a
    quiz rather than with an error stream. Wire shape frozen by
    tests/test_turn_toolloop_regressions.py / answer-quiz characterization.
    """
    if ran_tool:
        return None
    if any(q["kind"] == "final" for q in (pending_questions or [])):
        return None
    if current_phase(conn, session_id, session) != "final_quiz":
        return None

    # function-local imports: see module docstring (import-cycle seam)
    from app.services.learning import LearningService
    from app.services.sessions.turn_tools import _tool_result_summary

    try:
        learning = LearningService(conn, settings)
        final_result = await learning.generate_final_quiz(session_id, llm)
        final_questions = final_result.get("questions") or []
        if final_questions:
            return {
                "type": "tool_result",
                "name": "run_final_quiz",
                "summary": _tool_result_summary("run_final_quiz", {"kind": "final"}),
                "questions": final_questions,
            }
    except Exception:
        pass
    return None


async def maybe_recover_plan(
    conn: sqlite3.Connection,
    settings: Any,
    session: Any,
    session_id: str,
    llm: LLMClient,
) -> list[dict] | None:
    """Phase-recovery gate: rebuild a missing plan, or None when healthy.

    Dead-end signature (prod session e4ebd86c): phase is ``plan`` or
    ``teach`` -- phases that IMPLY a plan exists -- yet ``plan_nodes`` is
    EMPTY and ``plan_json`` is NULL, while graded probe evidence is already
    on record. This happens when the model narrates a lesson instead of
    driving the plan tools, or when the stream dies between phases: the
    learner is stranded with no plan to teach against and no continue path.

    When that exact combination is observed, rebuild the plan from the probe
    outcomes through the EXISTING planner (PlansService.generate_plan) and
    return its nodes so the caller can surface a ``build_plan`` frame and the
    lesson resumes normal flow on this very turn. Every healthy turn in
    plan/teach already carries nodes, so this returns None after two cheap
    indexed COUNTs; only the true dead-end pays for a planner round-trip.
    Any planner failure is swallowed: recovery degrades to the prior state
    rather than crashing the turn.
    """
    phase = current_phase(conn, session_id, session)
    if phase not in ("plan", "teach"):
        return None
    node_count = conn.execute(
        "SELECT COUNT(*) AS n FROM plan_nodes WHERE session_id = ?", (session_id,)
    ).fetchone()["n"]
    if node_count > 0:
        return None
    graded = conn.execute(
        "SELECT COUNT(*) AS n FROM quiz_questions "
        "WHERE session_id = ? AND status = 'answered'",
        (session_id,),
    ).fetchone()["n"]
    if graded <= 0:
        return None
    # function-local imports: see module docstring (import-cycle seam)
    from app.services.plans import PlansService

    try:
        result = await PlansService(conn, settings).generate_plan(session_id, llm)
    except Exception:
        return None
    nodes = result.get("plan") or []
    return nodes or None


def current_phase(conn: sqlite3.Connection, session_id: str, session: Any) -> str:
    """Fresh phase read; tools may have flipped it mid-turn.

    Falls back to the turn-start snapshot when the row is gone. Single home
    for this query -- turn.TurnMixin._current_phase delegates here.
    """
    row = conn.execute(
        "SELECT phase FROM sessions WHERE id = ?", (session_id,)
    ).fetchone()
    return row[0] if row is not None else session.phase