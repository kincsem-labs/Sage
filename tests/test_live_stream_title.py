from __future__ import annotations

"""Regression pins for the live-streaming + live-title-push wave.

Owner asks pinned here:
1. replies must stream INCREMENTALLY (delta frames as the provider emits
   them) instead of landing in big chunks -- including under the legacy
   SAGE_STREAMING=false deployment config, which used to route every turn
   through core.py's batching hybrid path and turn.py's single
   buffered_text emission;
2. thinking must stream as it arrives, never consolidated into one chunk;
3. the session title must be derivable DURING the turn and announced as an
   additive {"type": "title"} SSE event, so open clients update the header
   without a manual refresh; buffered_text survives only as the fallback
   channel for turns that shipped zero live deltas.

Wire shapes pinned: meta/done/tool_call/tool_result/reset untouched; the
title event is additive and fires at most once per turn.
"""

import asyncio
import json
import sqlite3

from app.llm.client.config import OllamaClientConfig
from app.llm.client.core import SageOllamaClient
from app.services.sessions import SessionService
from fastapi.testclient import TestClient

from app.main import create_app
from tests.conftest import sse_events, upload_txt


def _collect(agen):
    async def drain():
        return [item async for item in agen]

    return asyncio.run(drain())


def _never_disconnected():
    async def _false():
        return False

    return _false()


# ---------------------------------------------------------------------------
# client level: the hybrid path relays thinking + content live
# ---------------------------------------------------------------------------


class _StubStream:
    def __init__(self, responses):
        self._responses = list(responses)
        self.closed = False

    def __aiter__(self):
        return self

    async def __anext__(self):
        if self._responses:
            return self._responses.pop(0)
        raise StopAsyncIteration

    async def aclose(self):
        self.closed = True


def _hybrid_client() -> SageOllamaClient:
    # streaming=False + thinking=True is the exact routing that lands a turn
    # in _hybrid_chat (the legacy prod config: SAGE_STREAMING=false).
    return SageOllamaClient(
        OllamaClientConfig(
            host="http://stub.invalid",
            model="stub",
            streaming=False,
            thinking=True,
            max_retries=1,
            request_timeout=0.5,
        )
    )


def test_hybrid_relays_each_thinking_and_content_chunk_live():
    # Pre-fix the hybrid path batched ALL thinking into one consolidated
    # chunk and ALL content into one final chunk (the owner's "big chunks").
    # Each provider increment must reach the consumer as its own chunk.
    client = _hybrid_client()
    stream = _StubStream(
        [
            {"message": {"role": "assistant", "thinking": "Let me think"}, "done": False},
            {"message": {"role": "assistant", "thinking": " step by step"}, "done": False},
            {"message": {"role": "assistant", "content": "First sentence."}, "done": False},
            {"message": {"role": "assistant", "content": " Second one."}, "done": False},
            {"message": {"role": "assistant", "content": ""}, "done": True},
        ]
    )

    async def scenario():
        async def fake_next():
            class _StubChatClient:
                async def chat(self, **kwargs):
                    return stream

            return _StubChatClient(), "stub"

        client._next_client = fake_next
        return [chunk async for chunk in client.chat_stream([], None)]

    chunks = asyncio.run(scenario())
    thinking = [c.thinking for c in chunks if c.thinking]
    contents = [c.content for c in chunks if c.content]
    assert thinking == ["Let me think", " step by step"], thinking
    assert contents == ["First sentence.", " Second one."], contents
    terminal = chunks[-1]
    assert terminal.done and terminal.finish_reason == "stop"
    assert stream.closed, "underlying stream must close on normal exit"


def test_hybrid_terminal_chunk_carries_complete_tool_calls():
    # Live content deltas must not compromise tool-call integrity: calls
    # still accumulate and ride the terminal chunk complete.
    client = _hybrid_client()
    stream = _StubStream(
        [
            {"message": {"role": "assistant", "content": "checking"}, "done": False},
            {
                "message": {
                    "role": "assistant",
                    "content": "",
                    "tool_calls": [
                        {
                            "id": "c1",
                            "function": {"name": "run_probe", "arguments": {}},
                        }
                    ],
                },
                "done": True,
            },
        ]
    )

    async def scenario():
        async def fake_next():
            class _StubChatClient:
                async def chat(self, **kwargs):
                    return stream

            return _StubChatClient(), "stub"

        client._next_client = fake_next
        return [chunk async for chunk in client.chat_stream([], None)]

    chunks = asyncio.run(scenario())
    terminal = chunks[-1]
    assert terminal.done
    assert len(terminal.tool_calls) == 1
    assert terminal.tool_calls[0].name == "run_probe"
    streamed = "".join(c.content for c in chunks if c.content)
    assert streamed == "checking"


# ---------------------------------------------------------------------------
# turn level: deltas flow even under the legacy buffered deployment config
# ---------------------------------------------------------------------------


def test_turn_streams_deltas_incrementally_under_buffered_setting(conn, settings):
    # Prod-parity repro: SAGE_STREAMING=false used to suppress every delta
    # and emit ONE buffered_text. Deltas must now ride the wire as the model
    # emits them whatever the flag says.
    from tests.fakes.fake_llm import FakeLLM

    buffered = settings.model_copy(update={"streaming": False})
    service = SessionService(conn, buffered)
    session = service.create(
        goal="learn algebra", file_ids=[], grounding_mode="grounded"
    )
    service.set_phase(session.id, "teach")
    fake_llm = FakeLLM()
    fake_llm.script("explain", "One two three four five")

    events = _collect(
        service.turn(
            session.id,
            "explain groups",
            client_msg_id="ls1",
            llm=fake_llm,
            is_disconnected=_never_disconnected,
        )
    )
    types = [e["type"] for e in events]
    deltas = [e["delta"] for e in events if e["type"] == "delta"]
    assert len(deltas) == 5, events  # word-per-word from the fake
    assert "buffered_text" not in types, events
    assert types[-1] == "done"


def test_turn_streams_thinking_frames_unbatched(conn, settings):
    # Thinking events must arrive per provider chunk, never consolidated.
    from tests.fakes.fake_llm import FakeLLM

    class _ThinkingStreamFake(FakeLLM):
        async def stream_chat(self, messages, **kwargs):
            self.calls.append({"kind": "stream", "messages": list(messages)})
            yield {"type": "thinking", "thinking": "ponder "}
            yield {"type": "thinking", "thinking": "then answer"}
            yield {"type": "delta", "delta": "done thinking"}

    service = SessionService(conn, settings)
    session = service.create(
        goal="learn algebra", file_ids=[], grounding_mode="grounded"
    )
    service.set_phase(session.id, "teach")

    events = _collect(
        service.turn(
            session.id,
            "explain",
            client_msg_id="ts1",
            llm=_ThinkingStreamFake(),
            is_disconnected=_never_disconnected,
        )
    )
    thinking = [e["thinking"] for e in events if e["type"] == "thinking"]
    assert thinking == ["ponder ", "then answer"], events


def test_buffered_text_survives_only_as_zero_live_delta_fallback(conn, settings):
    # A turn whose prose arrives AFTER the model loop (tool-only dead end +
    # fallback completion) shipped zero live deltas, so buffered_text is
    # still its channel -- exactly once.
    from tests.fakes.fake_llm import FakeLLM

    buffered = settings.model_copy(update={"streaming": False})
    service = SessionService(conn, buffered)
    session = service.create(
        goal="learn recursion", file_ids=[], grounding_mode="grounded"
    )
    service.set_phase(session.id, "teach")
    fake_llm = FakeLLM()
    fake_llm.script_tool_events(
        [
            {
                "type": "tool_call",
                "name": "record_step_actions",
                "arguments": {"actions": []},
                "id": "call_sa",
            }
        ]
    )
    fake_llm.script("recursion", "")
    fake_llm.complete_json_responses = ["Recursion is self-reference."]

    events = _collect(
        service.turn(
            session.id,
            "explain recursion",
            client_msg_id="fb1",
            llm=fake_llm,
            is_disconnected=_never_disconnected,
        )
    )
    types = [e["type"] for e in events]
    buffered_texts = [e["text"] for e in events if e["type"] == "buffered_text"]
    assert buffered_texts == ["Recursion is self-reference."], events
    assert types[-1] == "done"


# ---------------------------------------------------------------------------
# title push: derived in-turn, announced additively, persisted
# ---------------------------------------------------------------------------


def _file_backed_session(client, goal="learn group theory"):
    record = upload_txt(
        client, "notes.md", "# Algebra\nGroups have an identity element.",
        "text/markdown",
    )
    response = client.post(
        "/api/sessions",
        json={"goal": goal, "file_ids": [record["id"]], "grounding_mode": "grounded"},
    )
    assert response.status_code == 200, response.text
    return response.json()


def test_first_file_backed_turn_pushes_title_event(app, monkeypatch):
    # The header must update WITHOUT a page refresh: the turn itself derives
    # the auto-title (file-backed session, default title) and announces it
    # as one additive {"type": "title"} event before done.
    from tests.fakes.fake_llm import FakeLLM

    fake_llm = FakeLLM()
    # "" substring matches every prompt, so the scripted reply doubles as
    # the derived title text -- deterministic for the pin.
    fake_llm.script("", "Group Theory Essentials")

    from app.llm.client import get_llm_client

    app.dependency_overrides[get_llm_client] = lambda: fake_llm
    with TestClient(app) as client:
        session = _file_backed_session(client)
        # teach phase: skip the deterministic opening-probe backstop so the
        # turn is a plain model turn (the title gate needs a real reply).
        conn = sqlite3.connect(str(app.state.settings.db_path))
        conn.row_factory = sqlite3.Row
        conn.execute(
            "UPDATE sessions SET phase = 'teach' WHERE id = ?", (session["id"],)
        )
        conn.commit()
        conn.close()

        with client.stream(
            "POST",
            f"/api/sessions/{session['id']}/turns",
            json={"message": "what is a group?", "client_msg_id": "t1"},
        ) as response:
            events = list(sse_events(response))

        titles = [e for e in events if e["type"] == "title"]
        assert len(titles) == 1, events
        assert titles[0]["title"] == "Group Theory Essentials", events
        types = [e["type"] for e in events]
        assert types.index("title") < types.index("done"), events
        assert types[-1] == "done"

        stored = client.get(f"/api/sessions/{session['id']}").json()
        # load_full nests the session row under "session"; the title must
        # have been PERSISTED by the turn (a refresh shows it without
        # relying on the live event).
        assert stored["session"]["title"] == "Group Theory Essentials", stored

        # Second turn: the title already differs from the creation default,
        # so no further title event may fire.
        fake_llm.script("", "Still teaching.")
        with client.stream(
            "POST",
            f"/api/sessions/{session['id']}/turns",
            json={"message": "keep going", "client_msg_id": "t2"},
        ) as response:
            events2 = list(sse_events(response))
        assert not any(e["type"] == "title" for e in events2), events2
    app.dependency_overrides.clear()


def test_title_push_survives_a_tool_running_first_turn(client, override_llm):
    # Regression pin for the LIVE-discovered starvation bug: prod teaching
    # turns almost ALWAYS call run_probe on their first turn. The original
    # guard skipped title derivation whenever ANY tool ran, which starved
    # the feature everywhere real traffic landed. Derivation input is
    # (goal, file excerpt) -- independent of tool calls -- so a
    # tool-running first turn with usable prose MUST still announce it.
    session = _file_backed_session(client, goal="learn group theory")
    conn = sqlite3.connect(str(client._transport.app.state.settings.db_path))
    conn.execute("UPDATE sessions SET phase = 'teach' WHERE id = ?", (session["id"],))
    conn.commit()
    conn.close()

    # Script a first stream that fires a harmless tool round, then closes with
    # prose; the title completion shares FakeLLM's "" substring match.
    override_llm.script_tool_events(
        [
            {
                "type": "tool_call",
                "name": "record_step_actions",
                "arguments": {"actions": []},
                "id": "call_sa_title",
            }
        ]
    )
    override_llm.script("", "Group Theory Essentials")

    with client.stream(
        "POST",
        f"/api/sessions/{session['id']}/turns",
        json={"message": "what is a group?", "client_msg_id": "tt1"},
    ) as response:
        events = list(sse_events(response))

    types = [e["type"] for e in events]
    titles = [e for e in events if e["type"] == "title"]
    assert len(titles) == 1, events
    assert titles[0]["title"] == "Group Theory Essentials", events
    # the title rides AFTER the tool result but BEFORE done
    assert types.index("title") < types.index("done"), events
    stored = client.get(f"/api/sessions/{session['id']}").json()["session"]["title"]
    assert stored == "Group Theory Essentials", stored


def test_title_event_never_fires_for_fileless_sessions(client, override_llm):
    # Exact-sequence surfaces stay clean: no files -> no derivation -> no
    # title event, ever.
    session = client.post(
        "/api/sessions",
        json={"goal": "learn algebra", "file_ids": [], "grounding_mode": "grounded"},
    ).json()
    override_llm.script("algebra", "Algebra is the study of symbols.")

    with client.stream(
        "POST",
        f"/api/sessions/{session['id']}/turns",
        json={"message": "explain algebra", "client_msg_id": "tf1"},
    ) as response:
        events = list(sse_events(response))

    assert not any(e["type"] == "title" for e in events), events
    assert events[-1]["type"] == "done"


def test_title_derivation_failure_never_breaks_the_turn(client, override_llm):
    # A wedged/failed title completion must skip silently: the turn still
    # completes with done and the persisted reply.
    session = _file_backed_session(client, goal="learn chemistry")
    conn = sqlite3.connect(str(client._transport.app.state.settings.db_path))
    conn.execute("UPDATE sessions SET phase = 'teach' WHERE id = ?", (session["id"],))
    conn.commit()
    conn.close()

    original = override_llm.complete_text

    async def exploding_complete_text(messages, **kwargs):
        if messages and "concise session title" in str(messages[0].get("content")):
            raise RuntimeError("title upstream exploded")
        return await original(messages, **kwargs)

    override_llm.complete_text = exploding_complete_text
    override_llm.script("", "Chemistry is interesting.")

    with client.stream(
        "POST",
        f"/api/sessions/{session['id']}/turns",
        json={"message": "chemistry", "client_msg_id": "td1"},
    ) as response:
        events = list(sse_events(response))

    assert not any(e["type"] == "error" for e in events), events
    assert not any(e["type"] == "title" for e in events), events
    assert events[-1]["type"] == "done"
    assert events[-1]["message_id"] is not None


def test_title_endpoint_and_turn_share_one_derivation_surface():
    # The REST endpoint and the in-turn push must not drift: both build the
    # prompt through app.services.titles.
    import app.api.sessions as sessions_module
    import app.services.sessions.turn as turn_module
    import app.services.titles as titles_module

    assert sessions_module.build_title_messages is titles_module.build_title_messages
    assert sessions_module.title_excerpt is titles_module.title_excerpt
    assert sessions_module.sanitize_title is titles_module.sanitize_title
    assert turn_module.build_title_messages is titles_module.build_title_messages