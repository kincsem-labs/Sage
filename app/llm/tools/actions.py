"""Tool handler implementations for the learning/teach/web tools."""
from __future__ import annotations

from pydantic import ValidationError

from app.errors import ModelOutputError
from app.llm.messages import make_system_prompt
from app.llm.structured_outputs import parse_exact_json, validate_output
from app.llm.tools.schemas import _KINDS, _SCHEMA_HINTS, _WEB_BLOCKED_TOKENS
from app.services.domain import Phase  # R-01 canonical phase values

_KNOWN_ERROR_CODES = frozenset(
    """empty_text empty_output duplicate_options correct_index_out_of_range quiz_count
    quiz_shape unsupported_output_kind duplicate_action_ids invalid_action
    script_content invalid_output invalid_json trailing_data auth rate_limit
    timeout connection bad_request upstream not_found""".split()
)


def _issue_code(exc: Exception) -> str:
    detail = getattr(exc, "detail", None)
    codes = detail.get("issue_codes") if isinstance(detail, dict) else None
    if isinstance(codes, list) and codes:
        return str(codes[0])
    errors = exc.errors() if isinstance(exc, ValidationError) else []
    if errors:
        return str(errors[0].get("type", "invalid_output"))
    message = str(exc)
    if message.startswith("Empty model output"):
        return "empty_output"
    exc_code = getattr(exc, "code", None)
    if isinstance(exc_code, str) and exc_code:
        return exc_code
    code = message.split(":", 1)[0].strip()
    return code if code in _KNOWN_ERROR_CODES else "invalid_output"


def _web_entry(result: dict) -> dict:
    url = str(result.get("url") or "")
    snippet = str(result.get("snippet") or result.get("content") or "")
    return {"title": str(result.get("title") or ""), "url": url, "snippet": snippet}


def _resolve_question_id(ctx, raw_id: str) -> str:
    # small models sometimes truncate or ordinal-number question ids when
    # grading; resolve to the real id so the grade still lands
    if not raw_id:
        return raw_id
    row = ctx.conn.execute(
        "SELECT id FROM quiz_questions WHERE id = ? AND session_id = ?",
        (raw_id, ctx.session_id),
    ).fetchone()
    if row is not None:
        return raw_id
    if raw_id.isdigit():
        if len(raw_id) >= 3:
            rows = ctx.conn.execute(
                "SELECT id FROM quiz_questions WHERE session_id = ? "
                "AND status != 'skipped' AND id LIKE ?",
                (ctx.session_id, f"{raw_id}%"),
            ).fetchall()
            if len(rows) == 1:
                return rows[0]["id"]
        rows = ctx.conn.execute(
            "SELECT id FROM quiz_questions WHERE session_id = ? "
            "AND status != 'skipped' ORDER BY created_at, rowid",
            (ctx.session_id,),
        ).fetchall()
        index = int(raw_id) - 1
        if 0 <= index < len(rows):
            return rows[index]["id"]
    elif len(raw_id) >= 4:
        rows = ctx.conn.execute(
            "SELECT id FROM quiz_questions WHERE session_id = ? AND id LIKE ?",
            (ctx.session_id, f"{raw_id}%"),
        ).fetchall()
        if len(rows) == 1:
            return rows[0]["id"]
    return raw_id


async def _run_web_search(arguments: dict, ctx) -> dict:
    from app.services.web_search import search_web

    query = str(arguments.get("query") or "").strip()
    budget = min(5, ctx.settings.context_chunk_budget)
    results = await search_web(ctx.settings.searxng_url, query, max_results=budget)
    allowed = [
        result
        for result in results
        if not any(t in str(result.get("url") or "") for t in _WEB_BLOCKED_TOKENS)
    ]
    return {"results": [_web_entry(result) for result in allowed]}


async def _run_generate(kind: str, arguments: dict, ctx) -> dict:
    # dispatch routes any generate_* name here; reject kinds the model
    # hallucinated (e.g. generate_mermaid) instead of generating them
    if kind not in _KINDS:
        return {"error": "unsupported_output_kind"}
    goal_topic = str(ctx.session_dict.get("goal") or "the session goal")
    topic = str(arguments.get("topic") or "").strip()
    if not topic:
        topic = str(getattr(ctx, "recent_user_text", "") or "").strip()
    if not topic:
        topic = goal_topic
    system = make_system_prompt(
        ctx.session_dict, ctx.mode, ctx.mastery_summary,
        lightweight=getattr(ctx.settings, "lightweight", False),
    )
    shape = _SCHEMA_HINTS.get(kind, "{}")
    user = (
        f"Generate ONLY the JSON for output_kind={kind} about: {topic}. "
        f"Return ONLY this exact JSON shape: {shape}. Fill every field. "
        f"The topic MUST stay within the current lesson thread ({topic}). "
        "Do not choose an unrelated subject."
    )
    if kind == "figure":
        user += (
            " The 'html' field MUST be a single self-contained <figure> fragment: "
            "inline CSS only (one <style> block inside the fragment), inline SVG "
            "for all drawing, NO JavaScript, NO <html>/<head>/<body>/<script> "
            "tags, NO external files, fonts, or CDNs (system fonts only). "
            "It must fit a 760px wide column. Everything the learner needs to "
            "understand it must be drawn or labeled inside the figure itself."
            " Design tokens (mandatory): figure sits on a #141414 canvas; "
            "panels use #191919 fill with 1px solid #2b2b2b borders; "
            "border-radius 0 everywhere; no gradients, no shadows, no glows; "
            "accent amber #e0a458; status trio green #4a7a5c, amber #e0a458, "
            "red-pink #eb6f92; colors appear only on strokes, labels, arrows, "
            "and thin 1-2px bars, never large fills; Inter for labels/captions, "
            "JetBrains Mono for numbers and axis labels, Newsreader for the "
            "figure title. Keep the figure simple and uncluttered: few elements, "
            "clear labeled arrows, readable text sizes (minimum 12px)."
        )
    messages = [
        {"role": "system", "content": system},
        {"role": "user", "content": user},
    ]
    validate_fn = ctx.validate_fn or validate_output
    output = None
    attempts_used = 0
    for attempt in range(2):
        text, error_text = await ctx.llm.complete_json(messages)
        try:
            if text is None:
                raise ValueError((error_text or "upstream").split(":", 1)[0])
            output = validate_fn(parse_exact_json(text), kind)
            attempts_used = attempt + 1
            break
        except (ModelOutputError, ValidationError, ValueError) as exc:
            stable_code = _issue_code(exc)
            if attempt:
                return {"error": stable_code}
            messages.append(
                {
                    "role": "assistant",
                    "content": text or f"(no usable answer: {stable_code})",
                }
            )
            messages.append(
                {
                    "role": "user",
                    "content": (
                        f"Your previous answer could not be used ({stable_code}). "
                        f"Return ONLY corrected JSON for output_kind={kind} about "
                        f"{topic}, EXACTLY this shape: {shape}"
                    ),
                }
            )
    if output is None:
        return {"error": "invalid_output"}
    conn = getattr(ctx, "conn", None)
    if conn is not None:
        # M4: every SUCCESSFUL generate_* result lands as one
        # generated_outputs row so tool-driven artifacts survive a refresh.
        # The retry loop above returns early on final failure, so exactly
        # one write happens here per success; failures persisted nothing.
        from app.services.structured_outputs import StructuredOutputService

        citations = [
            str(chunk["id"])
            for chunk in (getattr(ctx, "chunks", None) or [])
            if isinstance(chunk, dict) and chunk.get("id")
        ]
        await StructuredOutputService(conn, ctx.settings).persist_draft(
            ctx.session_id, kind, output, citations, attempts=attempts_used
        )
    payload = output.model_dump()
    payload["kind"] = kind
    return payload

def _learning_guard(ctx) -> dict | None:
    if getattr(ctx, "conn", None) is None:
        return {"error": "unavailable_in_context"}
    return None


def _strip_question(question: dict, fields: tuple[str, ...]) -> dict:
    return {field: question.get(field) for field in fields}


async def _run_probe(arguments: dict, ctx) -> dict:
    guard = _learning_guard(ctx)
    if guard:
        return guard
    from app.services.learning import LearningService

    service = LearningService(ctx.conn, ctx.settings)
    result = await service.generate_probe(ctx.session_id, ctx.llm)
    questions = [
        _strip_question(question, ("id", "question", "options", "difficulty"))
        for question in result.get("questions") or []
    ]
    return {
        "phase": Phase.PROBE,
        "count": len(questions),
        "questions": questions,
        "grading_hint": (
            "Grade replies with grade_answer using these exact question_id values."
        ),
    }


async def _run_grade_answer(arguments: dict, ctx) -> dict:
    guard = _learning_guard(ctx)
    if guard:
        return guard
    from app.services.learning import LearningService

    service = LearningService(ctx.conn, ctx.settings)
    question_id = _resolve_question_id(
        ctx, str(arguments.get("question_id") or "").strip()
    )
    result = service.answer_quiz(
        ctx.session_id,
        question_id,
        arguments.get("choice_index"),
        bool(arguments.get("idk") or False),
        confidence=arguments.get("confidence"),
        latency_ms=arguments.get("latency_ms"),
    )
    return result["result"]


async def _run_start_review(arguments: dict, ctx) -> dict:
    guard = _learning_guard(ctx)
    if guard:
        return guard
    from app.db import row_to_dict
    from app.services import review as review_service
    from app.services.sessions import question_dict

    cards = review_service.due_cards(ctx.conn, ctx.session_id)
    out = []
    for card in cards:
        item: dict = dict(card)
        if card.get("question_id"):
            q = row_to_dict(
                ctx.conn.execute(
                    "SELECT * FROM quiz_questions WHERE id = ?",
                    (card["question_id"],),
                ).fetchone()
            )
            if q:
                item["question"] = question_dict(q)
        out.append(item)
    return {"cards": out, "due_count": len(out)}


async def _run_build_plan(arguments: dict, ctx) -> dict:
    guard = _learning_guard(ctx)
    if guard:
        return guard
    from app.services.plans import PlansService

    service = PlansService(ctx.conn, ctx.settings)
    result = await service.generate_plan(ctx.session_id, ctx.llm)
    nodes = [
        {
            "node_key": node.get("node_key"),
            "title": node.get("title"),
            "depends_on": list(node.get("depends_on") or []),
            "status": node.get("status"),
            "position": node.get("position"),
        }
        for node in result.get("plan") or []
    ]
    # No plan flowchart is produced anymore (mermaid removed per user request).
    return {"phase": "plan", "nodes": nodes}


async def _run_final_quiz(arguments: dict, ctx) -> dict:
    guard = _learning_guard(ctx)
    if guard:
        return guard
    from app.services.learning import LearningService

    service = LearningService(ctx.conn, ctx.settings)
    result = await service.generate_final_quiz(ctx.session_id, ctx.llm)
    questions = [
        _strip_question(question, ("id", "question", "options", "difficulty"))
        for question in result.get("questions") or []
    ]
    return {
        "phase": Phase.FINAL_QUIZ,
        "count": len(questions),
        "questions": questions,
        "grading_hint": (
            "Grade replies with grade_answer using these exact question_id values."
        ),
    }
