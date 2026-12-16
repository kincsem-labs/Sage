"""R-01 regression lock: the quiz domain must stay single-sourced.

Before app/services/domain.py existed, FINAL_QUIZ_PASS_FRACTION lived twice as
independent copies (services/learning.py + services/sessions/turn.py) and the
IDK option / continue marker literals were hand-scattered. A one-sided change
silently changed grading or UI behavior. This file pins that all historical
import paths resolve the SAME canonical object.
"""
from app.services import domain
from app.services.domain import (
    CONTINUE_MARKER,
    FINAL_QUIZ_PASS_FRACTION,
    IDK_OPTION,
    Outcome,
    Phase,
    QuestionKind,
)
from app.services.learning import (  # historical import path -- must still work
    FINAL_QUIZ_PASS_FRACTION as LEARNING_PASS_BAR,
    IDK_OPTION as LEARNING_IDK,
)
from app.services.sessions.turn import (  # historical import path -- must still work
    HIDDEN_CONTINUE_PROMPT,
)


def test_pass_fraction_is_one_object_everywhere():
    assert LEARNING_PASS_BAR is FINAL_QUIZ_PASS_FRACTION
    assert float(FINAL_QUIZ_PASS_FRACTION) == 0.7


def test_hidden_continue_alias_is_canonical_marker():
    # turn.py keeps its historical name but must alias the canonical value
    assert HIDDEN_CONTINUE_PROMPT == CONTINUE_MARKER == "[continue-lesson]"


def test_idk_option_single_source_and_wire_value():
    assert LEARNING_IDK is IDK_OPTION
    assert IDK_OPTION == "I don't know"


def test_enum_values_are_exact_wire_strings():
    # StrEnum members compare equal to their plain-string wire forms; any JSON
    # payload emitted from these enums must stay byte-identical to history.
    assert [str(k) for k in QuestionKind] == ["probe", "check", "notes", "final"]
    assert str(Phase.FINAL_QUIZ) == "final_quiz"
    assert str(Outcome.IDK) == "idk"
    assert QuestionKind.PROBE == "probe"
    assert Outcome.CORRECT == "correct"


def test_duplicate_local_definitions_are_gone():
    src_turn = open("app/services/sessions/turn.py").read()
    src_learn = open("app/services/learning.py").read()
    # neither module may define its own numeric/string copy again
    assert "FINAL_QUIZ_PASS_FRACTION = 0.7" not in src_turn
    assert "FINAL_QUIZ_PASS_FRACTION = 0.7" not in src_learn
    assert 'HIDDEN_CONTINUE_PROMPT = "[continue-lesson]"' not in src_turn
