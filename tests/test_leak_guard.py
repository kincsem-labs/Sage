"""Hermetic coverage for _strip_leaked_calls, the gemma tool-call leak guard.

Contract as written: the function strips the known leak shapes (call:/[call:]/
<call:> markers, paren signatures, brace signatures) from any text handed to
it. It does not inspect tool_calls itself; the caller-side gate "strip only
when the response carries structured tool_calls" lives in
app/llm/client/core.py. Prose that merely mentions the word "call" or a tool
name without a signature shape passes through unchanged.
"""
from __future__ import annotations

from app.llm.client.leak_guard import _strip_leaked_calls


def test_slash_call_form_is_stripped():
    assert _strip_leaked_calls("Please pick one and call:run_probe/") == (
        "Please pick one and "
    )


def test_bracket_call_form_is_stripped():
    assert _strip_leaked_calls("Let me [call:grade_answer] now") == "Let me  now"


def test_angle_call_form_is_stripped():
    assert _strip_leaked_calls("I will <call:run_probe> to check.") == (
        "I will  to check."
    )


def test_angle_call_form_with_attributes_is_stripped():
    assert _strip_leaked_calls('I will <call:run_probe mode="quick"> now') == (
        "I will  now"
    )


def test_unterminated_angle_form_swallows_rest_of_line():
    # malformed fragment: an unclosed <call: drops the rest of its line
    assert _strip_leaked_calls("check <call:run_probe and then more prose") == (
        "check "
    )


def test_paren_signature_is_stripped():
    assert _strip_leaked_calls("First run_probe(topic='algebra') then done") == (
        "First  then done"
    )


def test_paren_signature_with_status_suffix_is_stripped():
    assert _strip_leaked_calls('build_plan(steps=[1]) status="ok"') == ""


def test_brace_signature_is_stripped():
    # the production leak form from the 2026-09-28 gemma findings
    text = 'record_step_actions: {actions: [{id: "continue", note: "ok"}]}'
    assert _strip_leaked_calls(text) == ""


def test_tight_brace_signature_is_stripped():
    assert _strip_leaked_calls("generate_quiz:{}") == ""


def test_nested_brace_signature_one_level_is_stripped():
    assert _strip_leaked_calls("record_step_actions: {plan: {steps: []}}") == ""


def test_bare_marker_strips_unknown_tool_names():
    # the call: marker form strips any name, not only known sage tools
    assert _strip_leaked_calls("call:foo is a placeholder") == " is a placeholder"


def test_paren_signature_only_strips_sage_tool_names():
    text = "fetch_data(url=1) and do_work()"
    assert _strip_leaked_calls(text) == text


def test_prose_call_phrase_unchanged():
    text = "The user said call me back later."
    assert _strip_leaked_calls(text) == text


def test_prose_call_colon_with_space_unchanged():
    # a space between "call:" and the name defeats the bare marker
    text = "please call: run_probe now"
    assert _strip_leaked_calls(text) == text


def test_prose_tool_name_mention_unchanged():
    text = "run the run_probe tool now"
    assert _strip_leaked_calls(text) == text


def test_clean_prose_returned_unchanged():
    text = "The quick brown fox jumps over the lazy dog."
    assert _strip_leaked_calls(text) == text


def test_empty_text_returned_unchanged():
    assert _strip_leaked_calls("") == ""


def test_leak_only_text_becomes_empty():
    assert _strip_leaked_calls("<call:run_probe>") == ""


def test_surrounding_prose_preserved_with_mixed_leaks():
    text = (
        'Sure! <call:run_probe> then call:grade_answer and '
        'record_step_actions: {actions: [{id: "continue"}]} done.'
    )
    cleaned = _strip_leaked_calls(text)
    assert "Sure!" in cleaned
    assert "done." in cleaned
    assert "run_probe" not in cleaned
    assert "grade_answer" not in cleaned
    assert "record_step_actions" not in cleaned


def test_uppercase_markers_unchanged():
    # the strip patterns are case-sensitive
    assert _strip_leaked_calls("CALL:run_probe") == "CALL:run_probe"
    assert _strip_leaked_calls("[CALL:run_probe]") == "[CALL:run_probe]"


def test_signature_requires_line_or_whitespace_prefix():
    # the signature lookbehind allows only whitespace or line start, so a
    # dotted prefix like "sage.run_probe(...)" is left alone
    text = "sage.run_probe(x=1)"
    assert _strip_leaked_calls(text) == text


def test_removal_does_not_collapse_whitespace():
    assert _strip_leaked_calls("a <call:x> b") == "a  b"


def test_status_suffix_on_bare_marker_is_stripped():
    assert _strip_leaked_calls("call:run_probe status='done'") == ""


def test_marker_at_line_start_after_newline_is_stripped():
    assert _strip_leaked_calls("line one\ncall:run_probe/\nline three") == (
        "line one\n\nline three"
    )


def test_marker_at_string_start_is_stripped():
    assert _strip_leaked_calls("call:run_probe/ done") == " done"