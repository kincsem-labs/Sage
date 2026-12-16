from __future__ import annotations

import json
import logging
import time
from dataclasses import dataclass
from typing import TYPE_CHECKING, Any, AsyncIterator, Awaitable, Callable

from app.config import validation_problems
from app.db import rows_to_dicts
from app.errors import (
    ConfigError,
    ConflictError,
    GenerationCancelled,
    NotFoundError,
    ProviderError,
)
from app.llm.base import TOOL_STATUS_ARGUMENT
from app.llm.client.leak_guard import _strip_leaked_calls
from app.llm.messages import (
    build_chat_messages,
    extract_citation_markers,
    format_location,
)
from app.llm.tools import available_tools, execute_tool
from app.services.domain import CONTINUE_MARKER, FINAL_QUIZ_PASS_FRACTION  # noqa: F401 (canonical re-export)

if TYPE_CHECKING:
    from app.llm.client import LLMClient
    from app.models import Session

SUFFICIENCY_NOTICE = (
    "I could not find supporting material in the sources you selected for this "
    "session, so I have nothing source-backed to base an answer on. You can add "
    "more study files, switch to grounded-plus-knowledge mode, or ask me to "
    "explain based on general knowledge."
)

# server-orchestrated hidden continue: clicking Continue must NOT surface as a
# visible user message. the UI sends the plain prompt with this marker so the
# turn pipeline can advance the plan before the model teaches the next node.
# R-01: CONTINUE_MARKER / FINAL_QUIZ_PASS_FRACTION come from the single-source
# module; the duplicate local definitions were deleted here.
HIDDEN_CONTINUE_PROMPT = CONTINUE_MARKER

# Bound on the conversation-arc digest (PERF-03): the full-history reload grew
# linearly per turn, so prompt cost was quadratic over a long session and
# eventually overflowed context. Only the most recent N complete messages are
# rendered; older history collapses into one "(K earlier messages omitted)"
# prefix line so the model still knows prior history exists.
CONVERSATION_ARC_MAX_MESSAGES = 150

# Non-blank message predicate that ALSO strips tabs/newlines: SQLite's TRIM()
# without a charset argument strips ONLY spaces, so a tab-only or newline-only
# message slipped past the blank filter and rendered a near-empty line in the
# conversation-arc digest. Two-arg TRIM(x, charset) removes exactly those
# leading/trailing characters; interior spacing and real content are untouched.
_NONBLANK_CONTENT_SQL = (
    "TRIM(COALESCE(content,''), char(9)||char(10)||char(13)||' ') != ''"
)

_MAX_TOOL_ITERATIONS = 6

# F7 wall-clock bound on a single turn. _MAX_TOOL_ITERATIONS caps HOW MANY
# tool loops may run, but nothing capped how LONG they could take: with the
# client's transport retries stacking underneath, a wedged upstream burned
# minutes per turn while the UI showed nothing. Budget is measured from the
# moment generation starts and checked BETWEEN tool-loop iterations only --
# an in-flight streaming completion always finishes its current attempt
# first. On overrun the turn stops iterating and ends through the EXISTING
# terminal-signal path (#45): raising ProviderError rides the same
# except-handler -> _error_event -> visible SSE error chunk as any other
# provider failure, so the frontend gains no new event shape. A dedicated
# 'budget' status event is DEFERRED to a wave where the frontend may change.
_TURN_WALL_CLOCK_BUDGET_SECONDS = 300.0
_TURN_BUDGET_MESSAGE = (
    "This reply took too long to generate. Please try again."
)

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


@dataclass
class ToolContext:
    settings: Any
    session_dict: dict
    chunks: list
    mastery_summary: str
    mode: Any
    llm: Any
    validate_fn: Any = None
    mermaid_validate: Any = None
    conn: Any = None
    session_id: str = ""


def _tool_result_summary(name: str, result: dict):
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


class TurnMixin:
    async def turn(
        self,
        session_id: str,
        user_text: str,
        *,
        client_msg_id: str,
        llm: LLMClient,
        is_disconnected: Callable[[], Awaitable[bool]],
    ) -> AsyncIterator[dict]:
        try:
            problems = validation_problems(self.settings)
            if problems:
                yield _error_event(ConfigError(problems))
                return

            session = self.get(session_id)

            existing = self.find_message(session_id, client_msg_id)
            if existing is not None:
                if existing["partial"] == 0:
                    yield {
                        "type": "done",
                        "message_id": existing["id"],
                        "client_msg_id": client_msg_id,
                        "replayed": True,
                    }
                    return
                if llm.is_inflight(session_id):
                    yield _error_event(
                        ConflictError(
                            "This message is already being generated for this session.",
                            detail={"client_msg_id": client_msg_id},
                        )
                    )
                    return

            cancel_event = llm.begin_inflight(session_id)
            # F7: wall-clock start of THIS turn's generation work. Checked
            # between tool-loop iterations below (never mid-stream).
            turn_started_at = time.monotonic()
            buffer: list[str] = []
            try:
                existing_marker = self.find_message(session_id, client_msg_id)
                if existing_marker is None:
                    self.persist_user_message(session_id, user_text)
                self.save_partial_marker(session_id, client_msg_id)

                chunks = await self.select_chunks_for_async(session, user_text)
                mode = session.grounding_mode
                strict_mode = mode == "strict" and not chunks

                # server-orchestrated continue: clicking Continue fires the
                # mid-lesson check on the node just taught, as a card, with NO
                # model call. the check's grade drives progression: correct ->
                # answer_quiz advances to the next node (which the model then
                # teaches in the answer turn's prose); wrong -> remediate and
                # the model re-teaches. the server, never the model, owns
                # advancement, so advance_lesson is not even a tool anymore.
                hidden_continue = user_text.strip() == HIDDEN_CONTINUE_PROMPT
                if hidden_continue and session.phase in ("teach", "plan", "remediate"):
                    from app.services.learning import LearningService
                    from app.services.plans import PlansService

                    if session.phase == "plan":
                        # first continue after the plan: the plan-turn prose
                        # already taught node 1, so make it current
                        try:
                            PlansService(self.conn, self.settings).approve(session_id)
                            session = self.get(session_id)
                        except Exception:
                            pass
                    learning = LearningService(self.conn, self.settings)
                    check = await learning.generate_check(session_id, llm)
                    check_questions = check.get("questions") or []
                    if check_questions:
                        yield {
                            "type": "tool_result",
                            "name": "check",
                            "summary": "check question ready",
                            "questions": check_questions,
                        }
                    yield {
                        "type": "done",
                        "message_id": None,
                        "client_msg_id": client_msg_id,
                        "replayed": False,
                        "actions": [],
                        "web_sources": [],
                    }
                    return
                if hidden_continue:
                    user_text = "continue"

                meta_chunks = [
                    {
                        "chunk_id": c["id"],
                        "file_name": c.get("file_name") or "?",
                        "location": format_location(c),
                        "preview": (c.get("text") or "")[:120],
                    }
                    for c in chunks
                ]
                yield {
                    "type": "meta",
                    "chunks": meta_chunks,
                    "insufficient": strict_mode,
                    "web_sources": [],
                }

                if strict_mode:
                    async for event in self._emit_sufficiency_notice(
                        session, client_msg_id, llm, cancel_event, is_disconnected
                    ):
                        yield event
                    return

                session_dict = session.model_dump()
                # real history for the model: session.model_dump() carries no
                # messages key, so _history_messages has read empty forever;
                # feed the actual conversation rows (partial + blank filtered
                # inside _history_messages)
                history_rows = rows_to_dicts(
                    self.conn.execute(
                        "SELECT role, content, partial FROM messages "
                        "WHERE session_id = ? ORDER BY created_at DESC LIMIT 80",
                        (session_id,),
                    )
                )
                session_dict["messages"] = list(reversed(history_rows))
                assistant_row = self.conn.execute(
                    "SELECT COUNT(*) AS n FROM messages WHERE session_id = ? "
                    "AND role = 'assistant' AND partial = 0",
                    (session_id,),
                ).fetchone()
                assistant_count = int(assistant_row["n"])
                # Include the assistant's previous reply so the model remembers its own
                # check/fill-in questions when grading short answers like "error".
                last_assistant_row = self.conn.execute(
                    "SELECT content FROM messages WHERE session_id = ? "
                    "AND role = 'assistant' AND partial = 0 AND "
                    + _NONBLANK_CONTENT_SQL + " "
                    "ORDER BY created_at DESC LIMIT 1",
                    (session_id,),
                ).fetchone()
                lesson_state = {
                    "teaching_turns": assistant_count,
                    "greeting_done": assistant_count > 0,
                    "definition_taught": assistant_count > 0,
                    "last_user_text": user_text,
                    "your_previous_reply": (last_assistant_row["content"] if last_assistant_row else "")[-400:],
                }
                pending_rows = self.conn.execute(
                    "SELECT id, kind, question FROM quiz_questions "
                    "WHERE session_id = ? AND status = 'pending' "
                    "ORDER BY created_at LIMIT 10",
                    (session_id,),
                ).fetchall()
                # Conversation arc: compact digest of the session so the model
                # always knows the story so far, even beyond the history window.
                # Bounded at the SQL layer (PERF-03): previously EVERY turn
                # fetched ALL session messages, making prompt cost grow
                # linearly per turn (quadratic cumulatively) and eventually
                # overflow context. Now only the most recent
                # CONVERSATION_ARC_MAX_MESSAGES complete messages are fetched
                # (newest-first via the session index, then reversed here), and
                # one cheap COUNT collapses the rest into a single prefix line.
                # For sessions shorter than the bound the arc bytes are
                # unchanged from the unbounded version.
                arc_total_row = self.conn.execute(
                    "SELECT COUNT(*) AS n FROM messages "
                    "WHERE session_id = ? AND partial = 0 AND "
                    + _NONBLANK_CONTENT_SQL,
                    (session_id,),
                ).fetchone()
                arc_rows = self.conn.execute(
                    "SELECT role, content FROM messages "
                    "WHERE session_id = ? AND partial = 0 AND "
                    + _NONBLANK_CONTENT_SQL + " "
                    "ORDER BY created_at DESC, rowid DESC LIMIT ?",
                    (session_id, CONVERSATION_ARC_MAX_MESSAGES),
                ).fetchall()
                arc_lines = []
                arc_omitted = max(int(arc_total_row["n"]) - len(arc_rows), 0)
                if arc_omitted:
                    arc_lines.append(f"({arc_omitted} earlier messages omitted)")
                # reverse the newest-first window back to chronological order;
                # rowid breaks timestamp ties deterministically (insertion
                # order), so equal-millisecond rows render oldest-first
                for row in reversed(arc_rows):
                    role = "Learner" if row["role"] == "user" else "You"
                    content = (row["content"] or "").replace("\n", " ")
                    # first sentence-ish snippet per message keeps it compact
                    snippet = content[:160] + ("…" if len(content) > 160 else "")
                    arc_lines.append(f"{role}: {snippet}")
                lesson_state["conversation_arc"] = "\n".join(arc_lines)

                lesson_state["pending_questions"] = [
                    {
                        "id": row["id"],
                        "kind": row["kind"],
                        "question": (row["question"] or "")[:140],
                    }
                    for row in pending_rows
                ]
                # spaced repetition: surface due FSRS cards so the model can
                # offer a review at a natural pause (the layer was invisible)
                try:
                    from app.services import review as review_service

                    lesson_state["due_review"] = review_service.due_cards(
                        self.conn, session_id
                    )[:5]
                except Exception:
                    lesson_state["due_review"] = []
                messages = build_chat_messages(
                    session_dict,
                    user_text,
                    chunks,
                    self.mastery_summary(session_id),
                    mode,
                    lesson_state=lesson_state,
                    lightweight=self.settings.lightweight,
                )
                tool_ctx = ToolContext(
                    settings=self.settings,
                    session_dict=session_dict,
                    chunks=chunks,
                    mastery_summary=self.mastery_summary(session_id),
                    mode=mode,
                    llm=llm,
                    conn=self.conn,
                    session_id=session_id,
                )
                turn_tools = available_tools(self.settings, mode=mode, lightweight=self.settings.lightweight)
                stashed_actions: list[dict] = []
                web_sources: list[dict] = []
                step_actions_recorded = False
                # Track recent calls to break duplicate-call loops (model sometimes
                # repeats the same tool call with the same arguments).
                recent_calls: list[tuple[str, str]] = []
                # Distinct tool_call ids already echoed into the message list.
                # One assistant row PER CALL (not per stream): parallel calls in
                # a single completion each get their own declaration, so every
                # tool result appended below has a matching assistant row ahead
                # of it (audit finding F5: the old once-per-stream echo orphaned
                # results for the 2nd+ parallel calls).
                echoed_call_ids: set[str] = set()

                ran_tool = False
                for _ in range(_MAX_TOOL_ITERATIONS):
                    # F7 wall-clock gate, BETWEEN iterations only: a wedged
                    # upstream plus stacked retries must not burn the whole
                    # budget into further attempts. Ends the turn through the
                    # EXISTING terminal-signal path (ProviderError -> below's
                    # except handler -> visible SSE error event); no new
                    # frontend event, nothing invented.
                    if (
                        _ > 0
                        and time.monotonic() - turn_started_at
                        >= _TURN_WALL_CLOCK_BUDGET_SECONDS
                    ):
                        logging.getLogger(__name__).warning(
                            "turn wall-clock budget (%ss) exceeded for session %s; ending turn",
                            _TURN_WALL_CLOCK_BUDGET_SECONDS,
                            session_id,
                        )
                        raise ProviderError("timeout", _TURN_BUDGET_MESSAGE)
                    had_tool_call = False
                    async for item in llm.stream_chat(
                        messages,
                        session_id=session_id,
                        cancel_event=cancel_event,
                        tools=turn_tools,
                    ):
                        if await is_disconnected():
                            llm.cancel_inflight(session_id)
                            raise GenerationCancelled(
                                "The client disconnected during generation."
                            )
                        if isinstance(item, str):
                            item = {"type": "delta", "delta": item}
                        event_type = item.get("type")
                        if event_type == "reset":
                            # upstream retried after a stall; drop attempt 1's
                            # partial text so the message doesn't duplicate
                            buffer.clear()
                            yield {"type": "reset"}
                            continue
                        if event_type == "thinking":
                            # Model's private reasoning, surfaced for the UI's
                            # collapsible "thinking" section.
                            yield {"type": "thinking", "thinking": item.get("thinking") or ""}
                            continue
                        if event_type == "tool_call":
                            had_tool_call = True
                            ran_tool = True
                            name = str(item.get("name") or "")
                            raw_arguments = item.get("arguments")
                            arguments = (
                                raw_arguments if isinstance(raw_arguments, dict) else {}
                            )
                            tool_call_event = {
                                "type": "tool_call",
                                "name": name,
                                "arguments": arguments,
                            }
                            model_status = arguments.get("status")
                            if isinstance(model_status, str) and model_status.strip():
                                tool_call_event["status"] = model_status
                            yield tool_call_event
                            # Assistant echo BEFORE the guard: one row per
                            # distinct tool_call id, so EVERY tool result below
                            # (including duplicate-guarded ones) has a matching
                            # declaration ahead of it. Previously this ran once
                            # per stream for the FIRST call only, orphaning the
                            # results of parallel calls (audit finding F5).
                            # For a single-call stream this is byte-identical
                            # to the old behavior: same row, same position.
                            call_id = str(item.get("id") or name)
                            if call_id not in echoed_call_ids:
                                messages.append(
                                    {
                                        "role": "assistant",
                                        "content": item.get("assistant_content")
                                        or None,
                                        "tool_calls": item.get("raw_tool_calls"),
                                    }
                                )
                                echoed_call_ids.add(call_id)
                            # Loop guard: same tool + same argument substance as
                            # a previous call this turn. Reserved server-owned
                            # UI args ('status') are excluded from the signature
                            # so varying the caption cannot defeat dedupe.
                            call_sig = _call_signature(name, arguments)
                            if call_sig in recent_calls and name != "grade_answer":
                                result = {
                                    "error": "duplicate_call",
                                    "summary": f"{name} already ran; use its earlier result and continue.",
                                    "hint": "Do not repeat this call. Respond to the learner now.",
                                }
                                messages.append(
                                    {
                                        "role": "tool",
                                        "tool_call_id": str(item.get("id") or name),
                                        "content": json.dumps(result),
                                    }
                                )
                                had_tool_call = False  # force exit to text pass
                                continue
                            recent_calls.append(call_sig)
                            if name == "record_step_actions" and step_actions_recorded:
                                result = {
                                    "note": "actions already recorded this turn",
                                    "actions": [],
                                }
                            else:
                                result = await execute_tool(name, arguments, tool_ctx)
                                if name == "record_step_actions" and not result.get(
                                    "error"
                                ):
                                    step_actions_recorded = True
                            # (assistant echo for this call id already appended
                            # above, before the duplicate guard)
                            messages.append(
                                {
                                    "role": "tool",
                                    "tool_call_id": str(item.get("id") or name),
                                    "content": json.dumps(result),
                                }
                            )
                            if (
                                name == "record_step_actions"
                                and not result.get("note")
                                and isinstance(result.get("actions"), list)
                            ):
                                stashed_actions = result["actions"]
                            elif name == "web_search" and not result.get("error"):
                                web_sources.extend(
                                    {
                                        "title": entry["title"],
                                        "url": entry["url"],
                                    }
                                    for entry in result.get("results", [])
                                )
                            tool_event = {
                                "type": "tool_result",
                                "name": name,
                                "summary": _tool_result_summary(name, result),
                            }
                            if name == "generate_mermaid" and not result.get("error"):
                                tool_event.update(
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
                                tool_event["artifact"] = {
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
                                tool_event["questions"] = result.get("questions", [])
                            if name == "run_final_quiz":
                                tool_event["questions"] = result.get("questions", [])
                            if name == "start_review":
                                tool_event["review_cards"] = result.get("cards", [])
                            if name == "build_plan":
                                # forward the nodes so the ui refreshes the
                                # sidebar plan in place; without them the
                                # client fell back to a full mid-stream reload
                                tool_event["nodes"] = result.get("nodes", [])
                                if result.get("plan_diagram"):
                                    tool_event["plan_diagram"] = result["plan_diagram"]
                            if name == "grade_answer" and not result.get("error"):
                                # the live cards color themselves from this payload
                                tool_event["grade"] = {
                                    k: result.get(k)
                                    for k in (
                                        "question_id",
                                        "outcome",
                                        "correct_index",
                                        "explanation",
                                        "retry_allowed",
                                    )
                                }
                            yield tool_event
                            continue
                        delta = item.get("delta") or ""
                        buffer.append(delta)
                        if getattr(getattr(self, "settings", None), "streaming", False):
                            yield {"type": "delta", "delta": delta}
                        # buffered mode: text emitted after loop as one
                        # simulated-typing event (see below)
                    if not had_tool_call:
                        break


                # leak guard: one source of truth, name-gated, carries the paren
                # and brace signature forms (see app/llm/client/leak_guard.py)
                full_text = _strip_leaked_calls("".join(buffer))
                # Deterministic opening probe: the model sometimes greets ("let me
                # check what you know") and stops without firing run_probe, leaving
                # no questions behind. On a first turn where it ran no tool at all,
                # generate the probe ourselves and queue its cards so they always
                # render instead of depending on the model to make the call.
                if (
                    not ran_tool
                    and assistant_count == 0
                    and session.phase in ("setup", "probe")
                    and not any(
                        q["kind"] == "probe"
                        for q in lesson_state.get("pending_questions", [])
                    )
                ):
                    try:
                        probe_result = await execute_tool("run_probe", {}, tool_ctx)
                        probe_questions = (
                            probe_result.get("questions")
                            if isinstance(probe_result, dict)
                            else []
                        )
                        if probe_questions:
                            yield {
                                "type": "tool_result",
                                "name": "run_probe",
                                "summary": _tool_result_summary("run_probe", probe_result),
                                "questions": probe_questions,
                            }
                    except Exception:
                        pass
                # Deterministic final quiz: when the session lands in the
                # final_quiz phase with no questions pending (last check
                # graded correct or the model simply finished teaching),
                # generate the closing quiz ourselves so the lesson always
                # ends with a summative round, never a bare "complete".
                if (
                    not ran_tool
                    and not any(
                        q["kind"] == "final"
                        for q in lesson_state.get("pending_questions", [])
                    )
                    and self._current_phase(session_id, session) == "final_quiz"
                ):
                    try:
                        from app.services.learning import LearningService

                        learning = LearningService(self.conn, self.settings)
                        final_result = await learning.generate_final_quiz(
                            session_id, llm
                        )
                        final_questions = final_result.get("questions") or []
                        if final_questions:
                            yield {
                                "type": "tool_result",
                                "name": "run_final_quiz",
                                "summary": _tool_result_summary(
                                    "run_final_quiz", {"kind": "final"}
                                ),
                                "questions": final_questions,
                            }
                    except Exception:
                        pass
                # Deterministic Continue: the model sometimes explains a node
                # without calling record_step_actions, leaving no advance
                # button. Every learning-arc turn that produced prose ends with
                # a continue action so the lesson never dead-ends on a wall of
                # text.
                current_phase = self._current_phase(session_id, session)
                if (
                    current_phase in ("plan", "teach", "remediate")
                    and not step_actions_recorded
                    and full_text.strip()
                ):
                    stashed_actions = [
                        {
                            "id": "continue",
                            "label": "Continue",
                            "prompt": CONTINUE_MARKER,
                        }
                    ]
                # If the model ran tools but never produced a closing reply (a
                # tool-only turn. gemma sometimes stops right after the last
                # tool_result), force one no-tools completion so the learner
                # always gets a prose response instead of a dead end.
                if ran_tool and not full_text.strip():
                    fallback = await self._fallback_prose_message(messages, llm)
                    if fallback:
                        full_text = fallback
                # Buffered mode (SAGE_STREAMING=false): emit the full sanitized reply
                # as a single simulated-typing event the UI animates word-by-word.
                # Single emission point: buffered_text fires AT MOST ONCE per turn.
                # The fallback branch above used to yield its own buffered_text and
                # then fell through to this same yield, doubling the wire bytes for
                # tool-only turns and running the UI's dedupeQuestionText twice
                # (audit finding F8). It now only assigns full_text; the guarded
                # yield below covers both the plain-buffered and fallback paths.
                if not getattr(self.settings, "streaming", False) and full_text:
                    yield {"type": "buffered_text", "text": full_text}
                sent_ids = {c["id"] for c in chunks}
                citations = [
                    marker
                    for marker in extract_citation_markers(full_text)
                    if marker in sent_ids
                ]
                # Skip persisting empty assistant turns (tool-only responses like
                # advance_lesson with no prose), they add blank bubbles in the UI
                # and noise in history.
                if full_text.strip():
                    message = self.persist_message(
                        session_id, client_msg_id, full_text, citations
                    )
                    if message is not None and stashed_actions:
                        # persist the turn's continue/actions so a page reload
                        # re-renders the chips; the live SSE path already sent them
                        self.conn.execute(
                            "UPDATE messages SET payload_json = ? WHERE id = ?",
                            (json.dumps({"actions": stashed_actions}), message.id),
                        )
                        self.conn.commit()
                    for citation in citations:
                        yield {"type": "citation", "chunk_id": citation}
                else:
                    message = None
                yield {
                    "type": "done",
                    "message_id": getattr(message, "id", None) if message else None,
                    "client_msg_id": client_msg_id,
                    "replayed": False,
                    "actions": stashed_actions,
                    "web_sources": web_sources,
                }
            except GenerationCancelled as exc:
                yield _error_event(exc)
            except ProviderError as exc:
                yield _error_event(exc)
            except Exception:  # noqa: BLE001 - never crash the SSE stream
                # mask internals from the client; the traceback is in the log
                logging.getLogger(__name__).exception(
                    "turn pipeline failed for session %s", session_id
                )
                yield _error_event(
                    ProviderError("upstream", "Unexpected error during generation.")
                )
            finally:
                self.persist_partial_content(session_id, client_msg_id, "".join(buffer))
                llm.end_inflight(session_id)
        finally:
            self.conn.close()

    def _current_phase(self, session_id: str, session: Session) -> str:
        # tools may have flipped the phase mid-turn; read it fresh once and
        # fall back to the turn-start snapshot when the row is gone
        row = self.conn.execute(
            "SELECT phase FROM sessions WHERE id = ?", (session_id,)
        ).fetchone()
        return row[0] if row is not None else session.phase

    async def _fallback_prose_message(self, messages: list[dict], llm) -> str:
        """Force one no-tools completion when a tool-only turn left no text.

        gemma sometimes stops right after the final tool_result instead of
        writing the closing reply. Retry without tools so the learner never sees
        a dead-end blank bubble. Returns empty string if the model still yields
        nothing.
        """
        try:
            prompt = (
                "Write a brief, warm closing reply to the learner now. Summarize "
                "what just happened (the tool steps ran) in 1-3 plain sentences. "
                "Do not call any tools."
            )
            # closing reply is prose: complete_text (no forced JSON mode)
            text, error_text = await llm.complete_text([*messages, {"role": "user", "content": prompt}])
            if isinstance(text, str) and text.strip():
                return text.strip()
        except Exception:
            return ""
        return ""

    async def _emit_sufficiency_notice(
        self,
        session: Session,
        client_msg_id: str,
        llm: LLMClient,
        cancel_event,
        is_disconnected: Callable[[], Awaitable[bool]],
    ) -> AsyncIterator[dict]:
        if await is_disconnected():
            llm.cancel_inflight(session.id)
            raise GenerationCancelled("The client disconnected during generation.")
        message = self.persist_message(
            session.id, client_msg_id, SUFFICIENCY_NOTICE, []
        )
        yield {"type": "delta", "delta": SUFFICIENCY_NOTICE}
        yield {
            "type": "done",
            "message_id": message.id,
            "client_msg_id": client_msg_id,
            "replayed": False,
        }

    async def retry_last_turn(
        self,
        session_id: str,
        client_msg_id: str,
        *,
        llm: LLMClient,
        is_disconnected: Callable[[], Awaitable[bool]],
    ) -> AsyncIterator[dict]:
        try:
            self.get(session_id)
            existing = self.find_message(session_id, client_msg_id)
            if existing is None:
                yield _error_event(
                    NotFoundError("message with client_msg_id", client_msg_id)
                )
                return
            if existing["partial"] == 0:
                yield {
                    "type": "done",
                    "message_id": existing["id"],
                    "client_msg_id": client_msg_id,
                    "replayed": True,
                }
                return
            last_user_text = self._last_user_message(session_id) or ""
            async for event in self.turn(
                session_id,
                last_user_text,
                client_msg_id=client_msg_id,
                llm=llm,
                is_disconnected=is_disconnected,
            ):
                yield event
        finally:
            self.conn.close()

    def _last_user_message(self, session_id: str) -> str | None:
        row = self.conn.execute(
            "SELECT content FROM messages WHERE session_id = ? AND role = 'user' "
            "ORDER BY created_at DESC LIMIT 1",
            (session_id,),
        ).fetchone()
        return row["content"] if row else None


def _error_event(exc: Exception) -> dict:
    code = getattr(exc, "code", "error")
    message = getattr(exc, "message", str(exc))
    detail = getattr(exc, "detail", None)
    retryable = getattr(exc, "retryable", False)
    # config problems carry their specifics in detail; surface it directly so
    # a misconfigured deployment tells the operator exactly what to fix
    if code == "config_error" and detail:
        message = f"{message} {detail}"
    return {
        "type": "error",
        "code": code,
        "message": message,
        "detail": str(detail) if detail is not None else None,
        "retryable": retryable,
    }
