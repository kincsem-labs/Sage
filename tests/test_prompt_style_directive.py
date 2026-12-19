"""Regression pins: the learner-facing style directive ships in the system
prompt (M2 commission -- prompt audit).

Prod complaints behind this pin:
- the model emits em dashes / en dashes in learner-facing text;
- it over-explains and narrates the interface/mechanics;
- it echoes grading internals (answer ids, choice mappings like
  ': C; 2: D; 3: B') or system-prompt content as visible prose.

The directive lives in ONE constant (``ANSWER_STYLE_DIRECTIVE`` in
app/llm/messages.py) injected into BOTH make_system_prompt variants, so it
rides every consumer that builds its system prompt through that function:
turn streaming, the teach ladder, plan/question/figure generation. These
tests pin presence + salient content in both variants and pin that the
phase arc and tool names survived untouched.
"""
from __future__ import annotations

from app.llm.messages import (
    ANSWER_STYLE_DIRECTIVE,
    PHASE_PLAYBOOK,
    SLIM_PHASE_PLAYBOOK,
    make_system_prompt,
)

_SESSION = {"goal": "learn calculus", "phase": "teach", "current_node_id": "n1"}


def _full() -> str:
    return make_system_prompt(_SESSION, "grounded", "")


def _lite() -> str:
    return make_system_prompt(_SESSION, "grounded", "", lightweight=True)


def _strict_lite_lessons() -> dict:
    return {
        "teaching_turns": 1,
        "greeting_done": True,
        "definition_taught": True,
        "last_user_text": "1: B",
        "your_previous_reply": "Recursion is self-reference.",
        "pending_questions": [],
    }


def test_directive_present_in_both_variants():
    assert ANSWER_STYLE_DIRECTIVE in _full()
    assert ANSWER_STYLE_DIRECTIVE in _lite()
    assert ANSWER_STYLE_DIRECTIVE in make_system_prompt(
        _SESSION, "strict", "", lesson_state=_strict_lite_lessons(), lightweight=True
    )


def test_directive_forbids_dash_glyphs_by_name():
    low = ANSWER_STYLE_DIRECTIVE.lower()
    # named in words (both dash forms), with the allowed replacements given
    assert "em dash" in low and "en dash" in low
    assert "comma" in low and "period" in low and "parenthes" in low


def test_directive_requires_concise_no_mechanics_narration():
    low = ANSWER_STYLE_DIRECTIVE.lower()
    assert "concise" in low
    assert "over-explain" in low or "overexplain" in low
    # interface/mechanics narration ban, worded for the model
    assert "interface" in low or "mechanic" in low or "buttons" in low


def test_directive_bans_echo_of_grading_internals_and_prompt_content():
    low = ANSWER_STYLE_DIRECTIVE.lower()
    assert "grading" in low
    # answer ids and raw choice-mapping echoes specifically
    assert "question id" in low or "id" in low
    assert "system prompt" in low


def test_directive_itself_contains_no_dash_glyphs():
    """Self-consistency: the rule banning dash glyphs must not ship any."""
    assert "\u2014" not in ANSWER_STYLE_DIRECTIVE  # em dash
    assert "\u2013" not in ANSWER_STYLE_DIRECTIVE  # en dash


def test_phase_arc_survives_untouched():
    # the commission keeps the arc + tool contracts intact
    for token in ("setup", "probe", "plan", "teach", "final quiz", "decide", "complete"):
        assert token in PHASE_PLAYBOOK.lower()
        assert token in SLIM_PHASE_PLAYBOOK.lower()
    for tool in ("run_probe", "grade_answer", "build_plan", "run_final_quiz"):
        assert tool in PHASE_PLAYBOOK
        assert tool in SLIM_PHASE_PLAYBOOK


def test_directive_rides_the_teach_ladder_system_prompt(conn, settings):
    """The ladder path builds its system prompt via make_system_prompt too:
    one insertion point covers hints/worked examples/walkthroughs."""
    import asyncio

    from app.services.sessions import SessionService
    from app.services.teach import TeachService
    from tests.fakes.fake_llm import FakeLLM

    service = SessionService(conn, settings)
    session = service.create(goal="learn fractions", file_ids=[], grounding_mode="grounded")
    llm = FakeLLM()
    llm.complete_json_responses = [
        '{"questions": [{"question": "What is 1/2 + 1/4?", "options": ["1/8", "3/8", "2/6", "I don\'t know"], "correct_index": 1, "explanation": "Common denominator 4: 2/4 + 1/4 = 3/4.", "topic": "fractions", "difficulty": 2}]}'
    ]
    teach = TeachService(conn, settings)
    probe = asyncio.run(
        __import__("app.services.learning", fromlist=["LearningService"]).LearningService(
            conn, settings
        ).generate_probe(session.id, llm)
    )
    qid = probe["questions"][0]["id"]
    conn.execute(
        "UPDATE quiz_questions SET status='answered', user_choice=0, outcome='incorrect', answered_at=created_at WHERE id=?",
        (qid,),
    )
    conn.commit()
    llm.calls.clear()
    asyncio.run(teach.hint(session.id, qid, llm))
    stream_calls = [c for c in llm.calls if c.get("kind") == "complete_text"]
    assert stream_calls, "ladder must go through complete_text"
    system_content = stream_calls[0]["messages"][0]["content"]
    assert ANSWER_STYLE_DIRECTIVE in system_content