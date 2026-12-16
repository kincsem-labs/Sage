'''Single source of truth for Sage quiz-domain vocabulary (audit item R-01).

Before this module FINAL_QUIZ_PASS_FRACTION existed twice as independent copies
(services/learning.py + services/sessions/turn.py) and the IDK option / continue
marker literals were hand-scattered; a one-sided change silently changed grading
or UI behaviour. Consumers import from here. Values are EXACTLY the historical
wire strings -- every JSON/SSE payload stays byte-identical. The names
FINAL_QUIZ_PASS_FRACTION / HIDDEN_CONTINUE_PROMPT remain importable from their
historical modules (they re-export the canonical object), so existing imports --
including characterization pins that hardcode wire literals on purpose -- keep
working untouched.
'''
from __future__ import annotations

from enum import StrEnum


class QuestionKind(StrEnum):
    """quiz_questions.kind values (wire strings unchanged)."""

    PROBE = "probe"
    CHECK = "check"
    NOTES = "notes"
    FINAL = "final"


class Phase(StrEnum):
    """sessions.phase lifecycle (mirrors SessionService.PHASES tuple)."""

    SETUP = "setup"
    PROBE = "probe"
    PLAN = "plan"
    TEACH = "teach"
    CHECK = "check"
    REMEDIATE = "remediate"
    FINAL_QUIZ = "final_quiz"
    COMPLETE = "complete"


class Outcome(StrEnum):
    """quiz_questions.outcome values written by grading/review."""

    CORRECT = "correct"
    INCORRECT = "incorrect"
    IDK = "idk"


# hard pass bar for the closing quiz: below it the session drops to remediate
# instead of being declared a success (2/7 is not mastery)
FINAL_QUIZ_PASS_FRACTION = 0.7

IDK_OPTION = "I don't know"

CONTINUE_MARKER = "[continue-lesson]"
