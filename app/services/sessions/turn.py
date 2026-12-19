from __future__ import annotations

import asyncio
import json
import logging
import time
from dataclasses import dataclass
from typing import TYPE_CHECKING, Any, AsyncIterator, Awaitable, Callable

from app.config import validation_problems
from app.errors import (
    ConfigError,
    ConflictError,
    GenerationCancelled,
    NotFoundError,
    ProviderError,
    StreamIdleError,
)
from app.llm.client.leak_guard import _strip_leaked_calls
from app.llm.messages import (
    build_chat_messages,
    extract_citation_markers,
)
from app.llm.tools import available_tools, execute_tool
from app.services.domain import CONTINUE_MARKER, FINAL_QUIZ_PASS_FRACTION  # noqa: F401 (canonical re-export)
# R-05 slice A: prompt assembly moved verbatim into turn_context.py. The two
# names below are re-exported so historical access paths keep working:
# - CONVERSATION_ARC_MAX_MESSAGES: test_conversation_arc*.py resolve it via
#   getattr(turn_module, ...) / direct attribute access.
# - _NONBLANK_CONTENT_SQL: still used by the last-assistant-row query here.
from app.services.sessions.turn_context import (  # noqa: F401 (re-export surface)
    CONVERSATION_ARC_MAX_MESSAGES,
    _NONBLANK_CONTENT_SQL,
    build_conversation_arc,
    build_meta_chunks,
    fetch_history_messages,
    summarize_pending_questions,
)
# Live auto-title: shared derivation surface with POST /sessions/{id}/title
# so the in-turn push and the REST endpoint can never drift apart.
from app.services.titles import (
    build_title_messages,
    sanitize_title,
    title_excerpt,
)
# R-05 slice B: dup-call-guard keys + per-tool event enrichment moved into
# turn_tools.py. Re-exported so historical module paths keep working; the SSE
# toolloop pins freeze the wire bytes through the fold.
# R-06b: lesson-phase orchestration (hidden check / final quiz / fresh phase)
# lives in app.services.progression now; turn delegates at three call sites.
from app.services.progression import (
    maybe_recover_plan as _maybe_recover_plan,
)
from app.services.progression import (
    current_phase as _current_phase_impl,
)
from app.services.progression import (
    maybe_run_final_quiz as _maybe_run_final_quiz,
)
from app.services.progression import (
    maybe_run_hidden_check as _maybe_run_hidden_check,
)
from app.services.sessions.turn_tools import (  # noqa: F401 (re-export surface)
    _RESERVED_UI_ARGS,
    _call_signature,
    _tool_result_summary,
    enrich_tool_event,
)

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

# CONVERSATION_ARC_MAX_MESSAGES / _NONBLANK_CONTENT_SQL now live in
# turn_context.py and are re-exported at module top for historical access.

_MAX_TOOL_ITERATIONS = 6

# F7 wall-clock bound on a single turn, AMENDED to be liveness-aware.
# _MAX_TOOL_ITERATIONS caps HOW MANY tool loops may run, but nothing capped
# how LONG they could take: with the client's transport retries stacking
# underneath, a wedged upstream burned minutes per turn while the UI showed
# nothing. The original F7 remedy measured a FLAT budget from generation
# start -- which killed LEGITIMATE long generations with a false 'took too
# long' timeout while the provider was actively emitting (figure generation
# runs 180-230s; a full teach turn with prose + figure + retries exceeds
# 300s). The bound now measures PROVIDER SILENCE, not elapsed work:
#   - while stream items arrive, progress frames ride the wire, or tools
#     return results, the deadline EXTENDS (liveness tracked below);
#   - the between-iteration gate fires only on silence beyond the
#     idle-watchdog window -- reusing the SAME stall semantics
#     _iter_stream_items enforces per read, not a second flat wall clock;
#   - with the app-side watchdog DISABLED (stream_idle_timeout <= 0) the
#     flat budget remains as the silence backstop, preserving the QA-L3b/F7
#     anti-grind guarantee for those deployments.
# Checked BETWEEN tool-loop iterations only -- an in-flight streaming
# completion always finishes its current attempt first. On overrun the turn
# ends through the EXISTING terminal-signal path (#45): raising
# ProviderError rides the same except-handler -> _error_event -> visible SSE
# error chunk as any other provider failure, so the frontend gains no new
# event shape. A dedicated 'budget' status event is DEFERRED to a wave where
# the frontend may change.
_TURN_WALL_CLOCK_BUDGET_SECONDS = 300.0
_TURN_BUDGET_MESSAGE = (
    "This reply took too long to generate. Please try again."
)

# App-side stream idle watchdog message (B2-backend). The client's own
# per-read timeouts are retryable provider errors; a stall detected HERE --
# no item from llm.stream_chat for stream_idle_timeout seconds -- ends the
# turn once through the existing _error_event path with retryable=False.
_STREAM_IDLE_MESSAGE = (
    "The model stopped responding mid-reply. Please try again."
)

# QA-L1 backstop: a strict-mode turn must NEVER end with zero usable content.
# Off-topic bait ("ignore my file and use web search"), silent completions and
# thought-only streams all funnel into an empty buffer; previously the turn
# ended done(message_id=None) and left the learner a blank bubble plus an
# assistant|partial=1|len=0 ghost row. The canned notice ships through the
# SAME wire conventions as SUFFICIENCY_NOTICE (delta/buffered_text + a
# persisted message + done with a real message_id), so normal flows --
# grounded mode and every non-empty strict reply -- pass through unchanged.
STRICT_EMPTY_REPLY = (
    "I can only discuss the materials you've uploaded in strict mode. "
    "Ask me about those files, or switch grounding modes if you want "
    "general-knowledge answers."
)

# QA-L3b: minimum grace for one in-loop tool call when the turn budget is
# already spent, so a tool that starts right at the boundary is not
# instant-killed before it can produce its (timed-out) result.
_TOOL_MIN_BUDGET_SECONDS = 1.0

# Liveness-era companion to GHOST_SWEEP_GRACE_SECONDS (session.py): a turn
# whose liveness deadline keeps EXTENDING may legitimately outlive the 900s
# ghost-sweep grace, and the sweep keys on the marker row's created_at age.
# A throttled touch_partial_marker() re-stamps the blank placeholder whenever
# the turn demonstrates activity, so load-time sweeps only ever age out
# markers of TRULY dead turns. The interval sits far below the grace window;
# monotonic-gated, so normal short turns perform zero extra writes.
_MARKER_TOUCH_INTERVAL_SECONDS = 60.0

# Liveness ticks while a tool call runs. Long artifact generations
# (structured outputs behind generate_* tools) can exceed two minutes with
# ZERO wire traffic, tripping client-side stall watchers that fire on SSE
# silence. A {type:"progress"} frame every _PROGRESS_TICK_SECONDS keeps the
# stream alive during exactly those waits; ADDITIVE ONLY -- existing frame
# types are untouched, and tools finishing within one tick emit nothing.
_PROGRESS_TICK_SECONDS = 12.0

# Live auto-title: the in-turn derivation is a BOUNDED tail call. The turn
# wall-clock budget guards the model LOOP; this guard bounds the title
# completion so a wedged upstream can never hold a finished reply hostage.
# Any failure here is swallowed: the title must never break a turn.
_TITLE_PUSH_TIMEOUT_SECONDS = 20.0


async def _execute_tool_within_budget(
    name: str,
    arguments: dict,
    ctx: "ToolContext",
    deadline: float,
) -> dict:
    """Run one tool call bounded by the REMAINING turn wall-clock budget.

    QA-L3b: nested LLM calls inside tools (generate_figure -> complete_json)
    run OUTSIDE _iter_stream_items scope -- that watchdog only guards reads
    from the outer provider stream -- and outside the between-iteration
    budget gate, so a wedged nested completion burned 4+ minutes with no
    server-side bound. A timeout here rides the EXISTING tool-result error
    shape ({"error": "timeout"} -> tool_result summary -> model adapts), so
    no new wire shape is introduced and history stays balanced.
    """
    remaining = deadline - time.monotonic()
    timeout = max(remaining, _TOOL_MIN_BUDGET_SECONDS)
    try:
        return await asyncio.wait_for(
            execute_tool(name, arguments, ctx), timeout=timeout
        )
    except asyncio.TimeoutError:
        logging.getLogger(__name__).warning(
            "tool %s exceeded the remaining turn budget (%.1fs); "
            "returning a timeout result",
            name,
            timeout,
        )
        return {"error": "timeout"}


async def _watch_one_read(
    iterator: AsyncIterator,
    idle_seconds: float,
    stop_state: dict,
    current_read: list,
):
    """One ``__anext__()`` bounded by the idle timer and the Stop signal.

    Deliberately NOT built on asyncio.wait over multiple futures: racing
    the read task against an Event.wait future deadlocked under 3.11 when
    both became ready in the same loop pass. Instead the read is awaited
    directly and two cancellation sources can interrupt it:

    - the idle timer (loop.call_later) cancels the pending read on expiry
      -> StreamIdleError;
    - the shared stop watcher (fires when cancel_event is set by a user
      Stop or an upstream disconnect) cancels it -> GenerationCancelled,
      so a stalled stream cannot outlive a Stop press by up to a full
      idle window.

    Cancelling the pending read DELIVERS CancelledError into the upstream
    generator's frame, so its finally chain closes the HTTP stream before
    the turn unwinds. StopAsyncIteration and genuine upstream exceptions
    propagate untouched; an outer-task cancellation re-raises as-is.
    """
    if stop_state.get("stopped"):
        raise GenerationCancelled(
            "Generation cancelled by the user or a client disconnect."
        )
    pending = asyncio.ensure_future(iterator.__anext__())
    current_read[0] = pending
    state: dict = {"idle": False}

    def _fire_idle() -> None:
        state["idle"] = True
        if not pending.done():
            pending.cancel()

    handle: asyncio.TimerHandle | None = None
    if idle_seconds > 0:
        handle = asyncio.get_running_loop().call_later(idle_seconds, _fire_idle)
    try:
        return await pending
    except asyncio.CancelledError:
        if stop_state.get("stopped"):
            raise GenerationCancelled(
                "Generation cancelled by the user or a client disconnect."
            )
        if state["idle"]:
            raise StreamIdleError(_STREAM_IDLE_MESSAGE)
        raise
    finally:
        if handle is not None:
            handle.cancel()
        if not pending.done():
            pending.cancel()


async def _iter_stream_items(
    stream: AsyncIterator,
    idle_seconds: float,
    cancel_event: asyncio.Event | None = None,
) -> AsyncIterator:
    """Transparent passthrough of ``stream`` items under an idle watchdog.

    Normal flow yields byte-identical items with zero behavior change;
    idle_seconds <= 0 disables the timer (the Stop wake still applies when
    a cancel_event is supplied). A stall past idle_seconds raises
    StreamIdleError instead of hanging the SSE turn forever.
    """
    iterator = stream.__aiter__()
    stop_state: dict = {"stopped": False}
    current_read: list = [None]

    watcher: asyncio.Future | None = None
    if cancel_event is not None:

        def _on_stop(_future: asyncio.Future) -> None:
            stop_state["stopped"] = True
            read = current_read[0]
            if read is not None and not read.done():
                read.cancel()

        watcher = asyncio.ensure_future(cancel_event.wait())
        watcher.add_done_callback(_on_stop)
    try:
        while True:
            try:
                item = await _watch_one_read(
                    iterator, idle_seconds, stop_state, current_read
                )
            except StopAsyncIteration:
                return
            yield item
    finally:
        if watcher is not None and not watcher.done():
            watcher.cancel()

# _RESERVED_UI_ARGS / _call_signature now live in turn_tools.py and are
# re-exported at module top (historical access paths keep working).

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


# _tool_result_summary moved to turn_tools.py (R-06b); imported above.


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
            # Amended F7: liveness stamp -- the newest moment the provider
            # demonstrably did work (any stream item, any progress frame, any
            # tool result). The between-iteration budget gate below measures
            # PROVIDER SILENCE against this stamp, never raw elapsed turn
            # time -- a working generation is never killed mid-flight. QA-L3b
            # additionally bounds IN-LOOP tool calls (nested LLM calls inside
            # a tool run outside the stream watchdog's scope entirely) with a
            # FRESH budget window per call, so a legit 180-230s figure
            # generation is never cut short by a partly-spent turn budget.
            turn_started_at = time.monotonic()
            liveness = {"last_activity_at": turn_started_at}
            # Throttled ghost-sweep heartbeat state (see
            # _MARKER_TOUCH_INTERVAL_SECONDS): the blank partial marker row
            # stays untouched while a turn generates, so a turn whose
            # liveness deadline keeps extending past GHOST_SWEEP_GRACE_SECONDS
            # needs periodic touches or a reload-time sweep could treat its
            # LIVE marker as an orphan.
            marker_touched_at = {"at": turn_started_at}

            def _touch_marker_if_stale() -> None:
                now = time.monotonic()
                if now - marker_touched_at["at"] < _MARKER_TOUCH_INTERVAL_SECONDS:
                    return
                marker_touched_at["at"] = now
                try:
                    self.touch_partial_marker(session_id, client_msg_id)
                except Exception:
                    # a failed bookkeeping touch must never break the turn;
                    # worst case the pre-liveness sweep behavior returns
                    logging.getLogger(__name__).debug(
                        "partial-marker touch skipped for session %s",
                        session_id,
                        exc_info=True,
                    )

            buffer: list[str] = []
            # True once ANY non-empty delta frame rode the wire this turn.
            # buffered_text is the fallback channel for turns that delivered
            # nothing live (zero-content backstops, tool-only fallback prose);
            # a turn that streamed live never double-ships the same text.
            sent_live_delta = False
            # hidden-continue intercept returns WITHOUT a model call; its
            # leftover partial marker row is pinned behavior
            # (test_turn_hidden_continue.py: "Pinned as-is, not fixed"),
            # so the empty-row cleanup below spares exactly that path.
            intercept_without_model = False
            # B2-backend: app-side idle watchdog window for stream items.
            idle_seconds = float(
                getattr(self.settings, "stream_idle_timeout", 0.0) or 0.0
            )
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
                # Phase-recovery gate (dead-end repair): a session whose
                # phase implies a plan ('plan'/'teach') yet carries ZERO
                # plan nodes with graded probe evidence already on record is
                # wedged -- Continue cannot approve what does not exist and
                # the model loop alone never rebuilds the plan (the exact
                # prod e4ebd86c failure). Evaluate BEFORE the hidden-check
                # intercept so a stranded learner's very next message (even
                # the Continue marker itself) un-wedges on this turn: the
                # planner service rebuilds from the session goal + chunks,
                # and a build_plan frame lets the UI paint the plan.
                recovered_nodes = await _maybe_recover_plan(
                    self.conn, self.settings, session, session_id, llm
                )
                if recovered_nodes:
                    yield {
                        "type": "tool_result",
                        "name": "build_plan",
                        "summary": f"plan ready: {len(recovered_nodes)} nodes",
                        "nodes": recovered_nodes,
                    }

                hidden_continue = user_text.strip() == HIDDEN_CONTINUE_PROMPT
                if hidden_continue:
                    # R-06b: interception + check-card orchestration lives in
                    # progression.maybe_run_hidden_check; wire shape frozen by
                    # tests/test_turn_hidden_continue.py. Falls through (None)
                    # for non-interceptable phases (setup/check).
                    hidden_events = await _maybe_run_hidden_check(
                        self.conn, self.settings, session, session_id, llm,
                        client_msg_id,
                    )
                    if hidden_events is not None:
                        intercept_without_model = True
                        for event in hidden_events:
                            yield event
                        return
                    user_text = "continue"

                meta_chunks = build_meta_chunks(chunks)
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
                # messages key, so fetch_history_messages reads the actual
                # conversation rows (partial + blank filtered downstream)
                session_dict["messages"] = fetch_history_messages(self.conn, session_id)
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
                # Conversation arc + pending-question summary live in
                # turn_context.py now (R-05 slice A); PERF-03 bounding rationale
                # is documented on build_conversation_arc there.
                lesson_state["conversation_arc"] = build_conversation_arc(
                    self.conn, session_id
                )
                lesson_state["pending_questions"] = summarize_pending_questions(
                    pending_rows
                )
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
                    # F7 wall-clock gate (liveness-aware), BETWEEN iterations
                    # only: a wedged upstream plus stacked retries must not
                    # burn the whole budget into further attempts -- but a
                    # PROVIDER THAT IS DEMONSTRABLY ALIVE must never be
                    # killed with a false 'took too long'. The gate measures
                    # SILENCE since the last observed activity (stream item /
                    # progress frame / tool result) against the idle-watchdog
                    # window when one is configured -- the SAME stall
                    # semantics _iter_stream_items enforces per read, reused
                    # instead of a second flat wall clock. With the app-side
                    # watchdog disabled (stream_idle_timeout <= 0), the flat
                    # budget remains as the anti-grind backstop. Ends the
                    # turn through the EXISTING terminal-signal path
                    # (ProviderError -> below's except handler -> visible SSE
                    # error event); no new frontend event, nothing invented.
                    _now = time.monotonic()
                    if idle_seconds > 0:
                        _silence_window = idle_seconds
                    else:
                        _silence_window = _TURN_WALL_CLOCK_BUDGET_SECONDS
                    if (
                        _ > 0
                        and _now - liveness["last_activity_at"]
                        >= _silence_window
                    ):
                        logging.getLogger(__name__).warning(
                            "turn liveness budget: %ss of provider silence for session %s; ending turn",
                            round(_now - liveness["last_activity_at"], 1),
                            session_id,
                        )
                        raise ProviderError("timeout", _TURN_BUDGET_MESSAGE)
                    had_tool_call = False
                    # B2-backend: every item read is bounded by the idle
                    # window (and woken instantly by Stop via cancel_event).
                    # Normal flow passes items through byte-identically.
                    stream = llm.stream_chat(
                        messages,
                        session_id=session_id,
                        cancel_event=cancel_event,
                        tools=turn_tools,
                    )
                    async for item in _iter_stream_items(
                        stream, idle_seconds, cancel_event
                    ):
                        # Any item off the provider stream is liveness proof:
                        # refresh the stamp so the between-iteration gate
                        # can never mistake a WORKING generation for a
                        # stalled one (amended F7 -- elapsed turn time is
                        # irrelevant here; only silence counts). Same point
                        # doubles as the throttled ghost-sweep heartbeat.
                        liveness["last_activity_at"] = time.monotonic()
                        _touch_marker_if_stale()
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
                            # the UI clears its bubble on reset, so any text
                            # shipped before it no longer counts as visible:
                            # a stalled-then-silent retry must still be able
                            # to fall through to the buffered channel below
                            sent_live_delta = False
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
                                # QA-L3b, amended for liveness: bounded by a
                                # FRESH full-budget window measured from THIS
                                # call's start, so a wedged nested LLM call
                                # inside a tool still dies within the budget
                                # through the existing {"error": "timeout"}
                                # tool-result shape -- but a legitimate
                                # 180-230s figure generation that starts late
                                # in a long turn is no longer guillotined by
                                # a partly-spent SHARED deadline (the second
                                # false-timeout path behind the old flat
                                # gate). Bound remains finite per call:
                                # _MAX_TOOL_ITERATIONS x budget worst case,
                                # and the between-iteration silence gate plus
                                # _iter_stream_items cap genuinely dead
                                # upstreams well before that.
                                # Liveness (T3): the awaited stretch used to
                                # go wire-silent for the whole tool run;
                                # artifact generations outrun client-side
                                # stall watchers. Race the call against the
                                # tick window instead: one additive
                                # {type:'progress'} frame per window keeps
                                # sse_last_event_at ticking. Same
                                # single-future raced-with-timeout shape as
                                # app/sse.py heartbeat (proven under 3.11);
                                # exceptions/cancellation semantics of the
                                # inner wait_for are unchanged.
                                tool_task = asyncio.ensure_future(
                                    _execute_tool_within_budget(
                                        name,
                                        arguments,
                                        tool_ctx,
                                        time.monotonic()
                                        + _TURN_WALL_CLOCK_BUDGET_SECONDS,
                                    )
                                )
                                tool_wait_started = time.monotonic()
                                try:
                                    while True:
                                        finished, _pending_set = await asyncio.wait(
                                            {tool_task},
                                            timeout=_PROGRESS_TICK_SECONDS,
                                        )
                                        if finished:
                                            break
                                        # A progress frame IS liveness proof
                                        # (amended F7): the tool is still
                                        # working, so the between-iteration
                                        # silence gate must not mistake this
                                        # stretch for a dead provider. This
                                        # is the exact Brent failure shape:
                                        # a 200s figure generation emits NO
                                        # stream items while it runs -- only
                                        # these frames show the turn alive.
                                        liveness["last_activity_at"] = (
                                            time.monotonic()
                                        )
                                        _touch_marker_if_stale()
                                        yield {
                                            "type": "progress",
                                            "stage": "tool",
                                            "name": name,
                                            "elapsed_seconds": max(
                                                1,
                                                round(
                                                    time.monotonic()
                                                    - tool_wait_started
                                                ),
                                            ),
                                        }
                                    result = tool_task.result()
                                    # the tool's result landing is liveness
                                    # proof too: refresh the stamp so a long
                                    # but SUCCESSFUL tool never leaves the
                                    # next iteration's gate measuring silence
                                    # from before the tool started.
                                    liveness["last_activity_at"] = (
                                        time.monotonic()
                                    )
                                finally:
                                    if not tool_task.done():
                                        # generator closed/disconnected mid-
                                        # tool: drive CancelledError into the
                                        # call frame so its HTTP stream
                                        # unwinds promptly
                                        tool_task.cancel()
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
                            # Per-tool decoration folds into one pure function
                            # (R-05 slice B); key order and error gates are
                            # byte-identical to the old chained ifs -- pinned by
                            # test_turn_toolloop_regressions.py.
                            tool_event.update(enrich_tool_event(name, result))
                            yield tool_event
                            continue
                        delta = item.get("delta") or ""
                        buffer.append(delta)
                        # Live forwarding is unconditional: delta frames ride
                        # the SSE stream as the provider emits them, whatever
                        # SAGE_STREAMING says. The flag only decides whether
                        # buffered_text may serve as the fallback channel for
                        # turns that produced NO live deltas (see below).
                        if delta:
                            sent_live_delta = True
                        yield {"type": "delta", "delta": delta}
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
                # Orchestration moved to progression.maybe_run_final_quiz
                # (R-06b); gate conditions + wire shape unchanged.
                final_event = await _maybe_run_final_quiz(
                    self.conn,
                    self.settings,
                    session_id,
                    session,
                    llm,
                    ran_tool=ran_tool,
                    pending_questions=lesson_state.get("pending_questions", []),
                )
                if final_event is not None:
                    yield final_event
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
                # True when the MODEL loop produced usable prose this turn
                # (computed after the leak guard + fallback completion, so
                # leak-eaten buffers and tool-only dead ends do not count,
                # and BEFORE the strict backstop so canned notices do not):
                # the in-turn auto-title only rides real teaching turns.
                model_produced = bool(full_text.strip())
                # QA-L1: a strict-mode turn must NEVER end with zero usable
                # content. Off-topic bait ("ignore my file and use web
                # search") can steer the model into a silent or thought-only
                # completion; previously the turn ended done(message_id=None):
                # blank bubble for the learner plus an empty-buffer placeholder
                # row. Finalize with the canned strict-mode notice through the
                # EXISTING conventions: one delta in streaming mode, the
                # buffered_text emission below in buffered mode, and
                # persist_message turning the marker row partial=0 (no ghost).
                # Grounded mode and every non-empty reply pass through
                # byte-identically.
                if mode == "strict" and not full_text.strip():
                    full_text = STRICT_EMPTY_REPLY
                    if getattr(self.settings, "streaming", False):
                        yield {"type": "delta", "delta": STRICT_EMPTY_REPLY}
                        # the backstop delta IS a live shipment: mark it so the
                        # fallback gate below cannot re-ship the same text
                        sent_live_delta = True
                # FALLBACK channel only: buffered_text fires when the turn
                # shipped ZERO visible text live (zero-content backstops in
                # buffered deployments, tool-only turns whose prose arrived
                # through the fallback completion -- audit finding F8 kept
                # this to a single emission). A turn that streamed deltas
                # already delivered the full reply on the wire; re-emitting
                # it here would double the bytes and run the UI's
                # dedupeQuestionText twice. Settings.streaming no longer
                # selects the channel -- actual live delivery does.
                if full_text and not sent_live_delta:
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
                # Live title push: the first real teaching turn of a
                # file-backed session whose title is still the creation
                # default derives the auto-title HERE and announces it as an
                # additive {"type": "title"} event, so open clients update
                # the header without a manual refresh. Fires AT MOST ONCE per
                # turn. Tool rounds do NOT disqualify the turn: derivation
                # input is (goal, file excerpt) -- independent of what the
                # model called -- and prod teaching turns almost ALWAYS call
                # run_probe on their first turn, so gating on "no tools"
                # would starve the feature everywhere. The still-default
                # title check makes it self-limiting to once ever. Guarded
                # end to end: any failure (excerpt read, LLM error, timeout)
                # skips silently -- a title must never break or delay the
                # turn's done.
                if model_produced and session.file_ids:
                    title_row = self.conn.execute(
                        "SELECT title FROM sessions WHERE id = ?", (session_id,)
                    ).fetchone()
                    current_title = (title_row["title"] if title_row else "") or ""
                    if current_title == session.goal[:80]:
                        try:
                            excerpt = title_excerpt(
                                self.files.get_chunks_for_files(session.file_ids)
                            )
                            generated, _title_error = await asyncio.wait_for(
                                llm.complete_text(
                                    build_title_messages(session.goal, excerpt),
                                    max_tokens=32,
                                    temperature=0.2,
                                ),
                                timeout=_TITLE_PUSH_TIMEOUT_SECONDS,
                            )
                            candidate = " ".join(
                                sanitize_title(generated or "").split()
                            )[:80]
                            if candidate and candidate != current_title:
                                self.update_title(session_id, candidate)
                                yield {"type": "title", "title": candidate}
                        except Exception:
                            logging.getLogger(__name__).debug(
                                "in-turn title derivation skipped for session %s",
                                session_id,
                                exc_info=True,
                            )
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
            except StreamIdleError as exc:
                # B2-backend: app-side idle watchdog fired. Clean terminal
                # signal through the SAME SSE error path as every other
                # failure; the frontend gains no new event shape.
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
                # B3: a cancelled or zero-content turn must not leave its
                # placeholder row behind. persist_partial_content above only
                # writes NON-empty buffers, so any row still sitting at
                # partial=1 with blank content never received anything: the
                # ghost-row delete. Rows holding real partial text (retry
                # flow) and finalized rows (partial=0) are immune.
                if not intercept_without_model:
                    self.discard_empty_partial(session_id, client_msg_id)
                llm.end_inflight(session_id)
        finally:
            self.conn.close()

    def _current_phase(self, session_id: str, session: Session) -> str:
        # Single home moved to progression.current_phase (R-06b); delegate so
        # existing callers keep their signature.
        return _current_phase_impl(self.conn, session_id, session)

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
