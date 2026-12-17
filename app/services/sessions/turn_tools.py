"""Tool-loop helpers extracted from turn.py (R-05 slice B).

Pure pieces only -- no yields, no LLM calls, no mixin state:

- ``_RESERVED_UI_ARGS`` / ``_call_signature``: the duplicate-call guard key
  (verbatim move from turn.py; re-exported there so historical access paths
  keep working).
- ``enrich_tool_event(name, result)``: the eight chained
  ``if name == ...`` blocks that decorated ``tool_result`` events before the
  yield, folded into one pure dict-building function. Branch bodies and their
  error-gate conditions moved VERBATIM; because each branch targets exactly
  one tool name, at most one contributes per event, so ``event.update(...)``
  produces the identical key-insertion order (and therefore identical SSE
  bytes) as the old sequential assignments. The toolloop regression pins
  (test_turn_toolloop_regressions.py) freeze the wire shape through the move.

Deliberately NOT moved (stays in turn.py): the streaming loop itself, dup-call
guard application, assistant echo bookkeeping, stashed-actions/web-sources
collection, probe/final-quiz injection -- those interleave yields and shared
mutable state (buffer, messages, recent_calls) and are slice C+ material, not
something to rush behind a "pure refactor" label.
"""

from __future__ import annotations

import json

from app.llm.base import TOOL_STATUS_ARGUMENT

# Model-filled but server-owned tool arguments. 'status' is injected into
# EVERY tool schema by the schema builders (app/llm/tools/schemas.py
# _STATUS_PROP, app/llm/base.py TOOL_STATUS_PARAMETER) purely so the UI can
# show a live "what am I doing" caption while the tool runs; no handler in
# app/llm/tools reads it. It must therefore never take part in the
# duplicate-call signature, or the model defeats dedupe simply by rewording
# the caption between two identical calls (audit finding F5). If another
# UI-only argument is ever added to the schemas, extend this set too.
_RESERVED_UI_ARGS = frozenset({TOOL_STATUS_ARGUMENT})


def _call_signature(name: str, arguments: dict) -> tuple[str, str]:
    """Duplicate-loop key: tool name + argument substance, minus the
    server-owned UI args the model varies freely (see _RESERVED_UI_ARGS)."""
    substance = {k: v for k, v in arguments.items() if k not in _RESERVED_UI_ARGS}
    return (name, json.dumps(substance, sort_keys=True))


def _tool_result_summary(name: str, result: dict):
    """One-line summary for the SSE tool_result event (verbatim move)."""
    if result.get("error"):
        return f"error: {result['error']}"
    embedded = result.get("summary")
    if isinstance(embedded, str) and embedded.strip():
        return embedded
    if name == "web_search":
        return [
            {"title": entry["title"], "url": entry["url"]}
            for entry in result.get("results", [])
        ]
    if name == "record_step_actions":
        return f"{len(result.get('actions', []))} actions"
    if result.get("kind"):
        return f"{result['kind']} ok"
    return ""


def enrich_tool_event(name: str, result: dict) -> dict:
    """Extra keys to merge onto the base tool_result event for this tool.

    Verbatim fold of the eight per-name decoration blocks that used to run
    inline between building ``tool_event`` and yielding it in turn(). Return
    value merges under the SAME key order the inline chain produced, because
    each block fires for exactly one tool name. Do not reorder keys inside a
    branch without checking test_turn_toolloop_regressions.py -- SSE byte
    identity is the contract.
    """
    extra: dict = {}
    if name == "generate_mermaid" and not result.get("error"):
        extra.update(
            {
                "kind": result.get("kind"),
                "title": result.get("title"),
                "source": result.get("source"),
                "diagram_type": result.get("diagram_type"),
            }
        )
    # Button-first: forward full artifact payloads so the UI
    # can render figure cards in the right rail
    # without any composer buttons or hardcoded prompts.
    if name == "generate_figure" and not result.get("error"):
        extra["artifact"] = {
            "kind": result.get("kind"),
            "title": result.get("title"),
            "source": result.get("source"),
            "latex": result.get("latex"),
            "html": result.get("html"),
            "questions": result.get("questions"),
            "items": result.get("items"),
            "diagram_type": result.get("diagram_type"),
        }
    if name == "run_probe":
        extra["questions"] = result.get("questions", [])
    if name == "run_final_quiz":
        extra["questions"] = result.get("questions", [])
    if name == "start_review":
        extra["review_cards"] = result.get("cards", [])
    if name == "build_plan":
        # forward the nodes so the ui refreshes the
        # sidebar plan in place; without them the
        # client fell back to a full mid-stream reload
        extra["nodes"] = result.get("nodes", [])
        if result.get("plan_diagram"):
            extra["plan_diagram"] = result["plan_diagram"]
    if name == "grade_answer" and not result.get("error"):
        # the live cards color themselves from this payload
        extra["grade"] = {
            k: result.get(k)
            for k in (
                "question_id",
                "outcome",
                "correct_index",
                "explanation",
                "retry_allowed",
            )
        }
    return extra