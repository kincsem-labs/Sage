"""Regression tests for the commissioned turn.py tool-loop bugs (audit F5 + F8).

F5: when one completion carries several PARALLEL tool_calls, the assistant
echo was appended only for the first call while EVERY tool result was
appended -- orphaning the later tool rows in the follow-up prompt -- and the
duplicate-call guard hashed the model-written 'status' caption along with
the real arguments, so reworded status slipped identical calls past dedupe.

F8: a tool-only turn that fell back to generated prose emitted buffered_text
TWICE (once from the fallback path, once from the generic buffered emit),
doubling wire bytes and running the UI's dedupeQuestionText twice.

Both tests fail against pre-fix main and pass after the fix; the red-before
and green-after outputs are recorded in the PR body.
"""
from __future__ import annotations

import asyncio
import json
import sqlite3

from app.services.sessions import SessionService
from tests.fakes.fake_llm import FakeLLM


async def _collect(generator):
    return [event async for event in generator]


async def _never_disconnected() -> bool:
    return False


def _tool_settings(settings):
    return settings.model_copy(update={"searxng_url": "http://searx.test"})


def _all_prompt_messages(fake_llm):
    """Every message list the fake LLM was handed, across all call kinds."""
    return [call["messages"] for call in fake_llm.calls if "messages" in call]


def _orphan_tool_call_ids(message_lists):
    """tool rows whose call id was never declared by an earlier assistant row.

    An orphan is a tool result riding in a prompt without a matching
    assistant tool_calls declaration ahead of it -- the shape Ollama/OpenAI
    clients reject or silently mis-correlate.
    """
    orphans = []
    for messages in message_lists:
        declared: set[str] = set()
        for m in messages:
            if m.get("role") == "assistant":
                for tc in m.get("tool_calls") or []:
                    if tc.get("id"):
                        declared.add(str(tc["id"]))
            elif m.get("role") == "tool":
                call_id = str(m.get("tool_call_id"))
                if call_id not in declared:
                    orphans.append(call_id)
    return orphans


def _assistant_echo_ids(message_lists):
    ids: set[str] = set()
    for messages in message_lists:
        for m in messages:
            if m.get("role") == "assistant":
                for tc in m.get("tool_calls") or []:
                    if tc.get("id"):
                        ids.add(str(tc["id"]))
    return ids


def test_parallel_tool_calls_dedupe_survives_status_variation_and_no_orphans(
    conn, settings, monkeypatch
):
    # F5 probe: ONE completion emits TWO parallel web_search calls with
    # identical substance ('what is recursion') but differing model-written
    # 'status' captions. Pre-fix this (a) ran the search twice because the
    # dup guard hashed the volatile status string, and (b) shipped the second
    # tool result with no assistant row declaring its call id.
    tool_settings = _tool_settings(settings)
    service = SessionService(conn, tool_settings)
    session = service.create(
        goal="learn recursion", file_ids=[], grounding_mode="grounded"
    )
    fake_llm = FakeLLM()

    searches: list[dict] = []

    async def fake_search(base_url, query, max_results=5):
        searches.append({"base_url": base_url, "query": query})
        return [
            {
                "title": "Recursion explained",
                "url": "https://example.com/recursion",
                "content": "self-reference",
            }
        ]

    monkeypatch.setattr("app.services.web_search.search_web", fake_search)
    fake_llm.script_tool_events(
        [
            {
                "type": "tool_call",
                "name": "web_search",
                "arguments": {
                    "query": "what is recursion",
                    "status": "Searching now...",
                },
                "id": "call_a",
            },
            {
                "type": "tool_call",
                "name": "web_search",
                "arguments": {
                    "query": "what is recursion",
                    "status": "Let me look that up for you...",
                },
                "id": "call_b",
            },
        ]
    )
    fake_llm.script("recursion", "Recursion is self-reference.")

    events = asyncio.run(
        _collect(
            service.turn(
                session.id,
                "Explain recursion",
                client_msg_id="c1",
                llm=fake_llm,
                is_disconnected=_never_disconnected,
            )
        )
    )

    # The UI still sees both parallel calls surfaced.
    tool_call_events = [e for e in events if e["type"] == "tool_call"]
    assert [e["name"] for e in tool_call_events] == ["web_search", "web_search"]
    assert not any(e["type"] == "error" for e in events)

    # (a) dedupe survives status variation: identical substance means ONE
    # search executes; the second call gets the duplicate_call error result.
    assert len(searches) == 1, (
        "status variation defeated the duplicate-call guard: "
        f"{len(searches)} searches ran: {searches}"
    )

    prompts = _all_prompt_messages(fake_llm)

    # (b) no orphaned tool results in ANY prompt the model was shown.
    orphans = _orphan_tool_call_ids(prompts)
    assert orphans == [], f"orphaned tool results (no matching echo): {orphans}"

    # every distinct call id got its OWN assistant echo, including the
    # duplicate-guarded second call.
    echoed = _assistant_echo_ids(prompts)
    assert {"call_a", "call_b"} <= echoed, (
        f"missing assistant echo for parallel calls; echoed={echoed}"
    )

    # the guarded duplicate's tool row carries the duplicate_call error,
    # telling the model to stop repeating and answer.
    tool_rows = [
        m for msgs in prompts for m in msgs if m.get("role") == "tool"
    ]
    by_id = {str(m.get("tool_call_id")): m for m in tool_rows}
    assert "call_b" in by_id, "duplicate call produced no tool result row"
    assert json.loads(by_id["call_b"]["content"]).get("error") == (
        "duplicate_call"
    )

    # persistence unaffected by the loop changes: one user row + exactly one
    # completed assistant row.
    check = sqlite3.connect(settings.db_path)
    check.row_factory = sqlite3.Row
    total = check.execute(
        "SELECT COUNT(*) AS n FROM messages WHERE session_id = ?",
        (session.id,),
    ).fetchone()["n"]
    assistants = check.execute(
        "SELECT COUNT(*) AS n FROM messages WHERE session_id = ? "
        "AND role = 'assistant' AND partial = 0",
        (session.id,),
    ).fetchone()["n"]
    check.close()
    assert total == 2, f"expected user+assistant rows, got {total}"
    assert assistants == 1, f"expected 1 completed assistant row, got {assistants}"


def test_tool_only_fallback_turn_emits_buffered_text_exactly_once(
    conn, settings, monkeypatch
):
    # F8 probe: tool-only turn (empty text pass) + buffered mode + fallback
    # prose. Pre-fix the fallback path yielded buffered_text AND the generic
    # buffered emit yielded the same full_text again: two identical events on
    # the wire. Exactly one must reach the consumer.
    tool_settings = _tool_settings(settings)
    tool_settings = tool_settings.model_copy(update={"streaming": False})
    service = SessionService(conn, tool_settings)
    session = service.create(
        goal="learn recursion", file_ids=[], grounding_mode="grounded"
    )
    fake_llm = FakeLLM()

    async def fake_search(base_url, query, max_results=5):
        return [
            {"title": "Recursion", "url": "https://example.com/r", "content": "self"}
        ]

    monkeypatch.setattr("app.services.web_search.search_web", fake_search)
    # Tool call, then the follow-up text pass yields EMPTY text (tool-only).
    fake_llm.script_tool_events(
        [
            {
                "type": "tool_call",
                "name": "web_search",
                "arguments": {"query": "what is recursion", "status": "Searching..."},
                "id": "call_ws",
            }
        ]
    )
    fake_llm.script("Explain recursion", "")
    prose = "Recursion is when a function calls itself."
    # Fallback completion returns the prose.
    fake_llm.complete_json_responses = [prose]

    events = asyncio.run(
        _collect(
            service.turn(
                session.id,
                "Explain recursion",
                client_msg_id="c1",
                llm=fake_llm,
                is_disconnected=_never_disconnected,
            )
        )
    )

    types = [e["type"] for e in events]
    assert "tool_call" in types and "tool_result" in types
    assert types[-1] == "done"

    buffered = [e for e in events if e["type"] == "buffered_text"]
    assert len(buffered) == 1, (
        f"buffered_text emitted {len(buffered)}x on a tool-only fallback turn; "
        "exactly one is allowed"
    )
    assert buffered[0]["text"] == prose

    done = events[-1]
    assert done["message_id"] is not None
    check = sqlite3.connect(settings.db_path)
    check.row_factory = sqlite3.Row
    persisted = check.execute(
        "SELECT content FROM messages WHERE id = ?", (done["message_id"],)
    ).fetchone()
    check.close()
    assert persisted is not None and persisted["content"] == prose