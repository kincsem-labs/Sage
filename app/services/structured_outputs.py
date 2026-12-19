from __future__ import annotations

import asyncio
import json
import logging
import sqlite3

from app.config import Settings
from app.errors import ModelOutputError
from app.llm.messages import build_chat_messages
from app.llm.structured_outputs import request_output
from app.models import (
    ChatOutputContent,
    ChatOutputEnvelope,
    FigureOutputContent,
    FigureOutputEnvelope,
    LatexOutputContent,
    LatexOutputEnvelope,
    MermaidOutputContent,
    MermaidOutputEnvelope,
    QuizOutputContent,
    QuizOutputEnvelope,
    StructuredOutputRequest,
    StructuredQuizQuestion,
    TeachOutputContent,
    TeachOutputEnvelope,
    TodoItem,
    TodoOutputContent,
    TodoOutputEnvelope,
    ValidationMetadata,
)
from app.services.mermaid import validate_mermaid
from app.services.sessions import SessionService
from app.util import new_id, utc_now

try:
    from app.services.web_search import search_web
except ImportError:
    search_web = None

_GENERATION_TIMEOUT_MESSAGE = (
    "The model took too long to respond. Please try again."
)


class StructuredOutputService:
    def __init__(self, conn: sqlite3.Connection, settings: Settings) -> None:
        self.conn = conn
        self.sessions = SessionService(conn, settings)

    async def generate(self, session_id: str, request: StructuredOutputRequest, llm):
        session = self.sessions.get(session_id)
        chunks = self.sessions.select_chunks_for(session, request.prompt)
        if session.grounding_mode == "strict" and not chunks:
            error = ModelOutputError(
                "No source material is available to answer from in strict mode.",
                detail={"issue_codes": ["insufficient_context"]},
            )
            error.retryable = True
            raise error
        web_results = None
        if (
            search_web is not None
            and self.sessions.settings.searxng_url
            and session.grounding_mode == "grounded"
        ):
            try:
                max_results = min(5, self.sessions.settings.context_chunk_budget)
                web_results = await search_web(
                    self.sessions.settings.searxng_url,
                    request.prompt,
                    max_results=max_results,
                )
            except Exception:
                logging.getLogger("app").warning("web search failed", exc_info=True)
                web_results = None
        messages = build_chat_messages(
            session.model_dump(),
            self._prompt(request),
            chunks,
            self.sessions.mastery_summary(session_id),
            session.grounding_mode,
            web_results=web_results,
            lightweight=self.sessions.settings.lightweight,
        )
        validator = self._validate_mermaid if request.output_kind == "mermaid" else None
        budget = self.sessions.settings.artifact_timeout_seconds
        if budget > 0:
            try:
                draft, attempts, diagram_type = await asyncio.wait_for(
                    request_output(llm, messages, request, semantic_validator=validator),
                    timeout=budget,
                )
            except asyncio.TimeoutError:
                logging.getLogger(__name__).warning(
                    "structured output generation exceeded the wall-clock "
                    "budget (%.1fs)",
                    budget,
                )
                error = ModelOutputError(
                    _GENERATION_TIMEOUT_MESSAGE,
                    detail={"issue_codes": ["generation_timeout"]},
                )
                error.retryable = True
                raise error
        else:
            draft, attempts, diagram_type = await request_output(
                llm, messages, request, semantic_validator=validator
            )
        content, kind = await self._build_content(
            draft, request.output_kind, diagram_type
        )
        citations = [chunk["id"] for chunk in chunks]
        envelope = self._envelope(
            session_id,
            kind,
            content,
            citations,
            attempts,
        )
        try:
            self._persist(session_id, envelope)
        except Exception:
            # durable storage is additive: a failed write must never turn a
            # successfully generated artifact into a POST error
            logging.getLogger(__name__).warning(
                "generated output could not be persisted", exc_info=True
            )
        return envelope

    @staticmethod
    def _title_for(content) -> str | None:
        title = getattr(content, "title", None)
        if isinstance(title, str) and title.strip():
            return title.strip()[:200]
        questions = getattr(content, "questions", None)
        if questions:
            return f"{len(questions)} questions"
        return None

    async def persist_draft(
        self, session_id: str, kind: str, draft, citations=None, attempts=1
    ) -> None:
        """Persist one VALIDATED tool-path draft as a full envelope row.

        Same storage shape as ``_persist`` (GET /sessions/{id}/outputs reads
        ``payload.content.*``), so a generate_* tool result survives a page
        refresh exactly like a POST-generated one. Callers persist AFTER
        their own validation succeeds and return early on final failure, so
        exactly one row exists per success and none per failure; no second
        LLM call happens here. A failed write is logged and swallowed, never
        propagated. Quiz drafts are skipped: those artifacts persist through
        their learning-service paths, and a generate_quiz-style tool must not
        double-write them.
        """
        try:
            content, resolved_kind = await self._build_content(draft, kind)
        except Exception:
            logging.getLogger(__name__).warning(
                "tool-path draft could not be built for persistence", exc_info=True
            )
            return
        if isinstance(content, QuizOutputContent):
            return
        envelope = self._envelope(
            session_id,
            resolved_kind,
            content,
            list(citations or []),
            max(1, min(int(attempts), 2)),
        )
        try:
            self._persist(session_id, envelope)
        except Exception:
            logging.getLogger(__name__).warning(
                "tool-path generated output could not be persisted", exc_info=True
            )

    def _persist(self, session_id: str, envelope) -> None:
        """Store one successfully generated artifact so refreshes keep it.

        Additive: the POST contract is untouched, the row simply makes the
        same envelope readable back through GET /sessions/{id}/outputs. The
        row id IS the envelope's output_id, so a client can match the POST
        response against a later GET.
        """
        content = envelope.content
        self.conn.execute(
            "INSERT INTO generated_outputs "
            "(id, session_id, kind, title, payload_json, created_at) "
            "VALUES (?, ?, ?, ?, ?, ?)",
            (
                envelope.output_id,
                session_id,
                envelope.kind,
                self._title_for(content),
                envelope.model_dump_json(),
                utc_now(),
            ),
        )
        self.conn.commit()

    def list_outputs(self, session_id: str) -> list[dict]:
        """Persisted artifacts for a session, oldest first."""
        rows = self.conn.execute(
            "SELECT id, session_id, kind, title, payload_json, created_at "
            "FROM generated_outputs WHERE session_id = ? "
            "ORDER BY created_at, rowid",
            (session_id,),
        ).fetchall()
        outputs: list[dict] = []
        for row in rows:
            record = dict(row)
            payload = record.pop("payload_json")
            try:
                parsed = json.loads(payload)
            except (json.JSONDecodeError, TypeError):
                parsed = None
            outputs.append(
                {
                    **record,
                    "payload": parsed,
                    "status": (parsed or {}).get("validation", {}).get("status"),
                }
            )
        return outputs

    @staticmethod
    async def _validate_mermaid(draft) -> str:
        return await validate_mermaid(draft.source)

    @staticmethod
    def _prompt(request: StructuredOutputRequest) -> str:
        schemas = {
            "chat": '{"content":"..."}',
            "mermaid": '{"title":"...","source":"graph TD\\n A-->B"}',
            "todo": '{"title":"...","items":[{"text":"...","done":false}]}',
            "quiz": '{"questions":[{"question":"...","options":["...","..."],"correct_index":0,"explanation":"...","topic":"...","difficulty":3}]}',
            "teach": '{"content":"...","latex_blocks":["$$...$$"],"actions":[{"id":"continue","label":"Continue","prompt":"..."}]}',
            "latex": '{"title":"...","latex":"..."}',
            "figure": '{"title":"...","html":"<figure>...</figure>"}',
        }
        tokens = (
            " For a figure, the 'html' field MUST be a single self-contained "
            "<figure> fragment: inline CSS only, inline SVG for all drawing, no "
            "JavaScript, no external files/fonts/CDNs, fits a 760px column. "
            "Design tokens: #141414 canvas, #191919 panels with 1px #2b2b2b "
            "borders, border-radius 0, no gradients or shadows, amber #e0a458 "
            "accent, status trio #4a7a5c/#e0a458/#eb6f92 on strokes/labels only."
            if request.output_kind == "figure"
            else ""
        )
        return (
            f"Create a {request.output_kind} artifact for this learner request. "
            f"For a quiz, return exactly {request.count} questions. "
            f"Return ONLY JSON matching this shape: {schemas[request.output_kind]}. "
            "Do not include IDs, positions, citations, or metadata. "
            f"Learner request: {request.prompt}"
            f"{tokens}"
        )

    async def _build_content(
        self, draft, output_kind: str, diagram_type: str | None = None
    ):
        if output_kind == "chat":
            return ChatOutputContent(content=draft.content), "chat"
        if output_kind == "mermaid":
            return (
                MermaidOutputContent(
                    title=draft.title,
                    source=draft.source,
                    diagram_type=diagram_type or "unknown",
                ),
                "mermaid",
            )
        if output_kind == "todo":
            items = [
                TodoItem(id=new_id(), position=index, text=item.text, done=item.done)
                for index, item in enumerate(draft.items)
            ]
            return TodoOutputContent(title=draft.title, items=items), "todo"
        if output_kind == "quiz":
            questions = [
                StructuredQuizQuestion(
                    id=new_id(),
                    position=index,
                    question=item.question,
                    options=item.options,
                    correct_index=item.correct_index,
                    explanation=item.explanation,
                    topic=item.topic,
                    difficulty=item.difficulty,
                )
                for index, item in enumerate(draft.questions)
            ]
            return QuizOutputContent(questions=questions), "quiz"
        if output_kind == "teach":
            return (
                TeachOutputContent(
                    content=draft.content,
                    latex_blocks=list(draft.latex_blocks),
                    actions=list(draft.actions),
                ),
                "teach",
            )
        if output_kind == "latex":
            return LatexOutputContent(title=draft.title, latex=draft.latex), "latex"
        if output_kind == "figure":
            return FigureOutputContent(title=draft.title, html=draft.html), "figure"
        raise ModelOutputError("Unsupported structured output kind.")

    @staticmethod
    def _envelope(session_id, kind, content, citations, attempts):
        common = {
            "schema_version": "1",
            "output_id": new_id(),
            "session_id": session_id,
            "kind": kind,
            "content": content,
            "citations": citations,
            "validation": ValidationMetadata(attempts=attempts),
        }
        envelope_types = {
            "chat": ChatOutputEnvelope,
            "mermaid": MermaidOutputEnvelope,
            "todo": TodoOutputEnvelope,
            "quiz": QuizOutputEnvelope,
            "teach": TeachOutputEnvelope,
            "latex": LatexOutputEnvelope,
            "figure": FigureOutputEnvelope,
        }
        return envelope_types[kind](**common)
