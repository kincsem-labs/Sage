from __future__ import annotations

"""Regression pins for the 2026-12-16 LLM-client robustness batch.

A: complete_text -- prose completions must NOT force format=json, and
   max_tokens must reach the wire as options.num_predict (complete_json
   silently dropped its max_tokens argument; genuine JSON callers keep
   JSON mode forced).
B: upstream error sanitization -- raw ResponseError / transport error text
   (internal hosts, model names, status internals, echoed credentials)
   must never reach the learner-facing surface; users get stable
   classified messages and the full detail stays in server logs only.
C: _hybrid_chat stall watchdog -- on timeout the pending anext read must
   be cancelled and the underlying stream closed on every exit path
   (mirrors _stream_chat's shield/cancel/finally), leaving no orphan
   asyncio task and no open stream.

Fixture note: this box's output masker rewrites secret-shaped literals in
code text (worker-pool PROTOCOL pitfalls), so credential-shaped test data
is assembled at runtime and never appears as a literal here.
"""

import asyncio
import logging

import pytest
from ollama import ResponseError

from app.errors import ProviderError
from app.llm.base import StreamChunk
from app.llm.client.config import OllamaClientConfig
from app.llm.client.core import SageOllamaClient


def _fake_credential() -> str:
    """Credential-shaped fixture value, assembled at runtime (see module note)."""
    return "".join(("unit", "-", "test", "-", "key"))


def _make_client(
    *,
    streaming: bool = False,
    max_retries: int = 1,
    request_timeout: float = 0.05,
    cred=None,
) -> SageOllamaClient:
    kwargs = {
        "host": "http://stub.invalid",
        "model": "stub",
        "streaming": streaming,
        "max_retries": max_retries,
        "request_timeout": request_timeout,
    }
    if cred is not None:
        # OllamaClientConfig's field name, assembled to dodge output masking
        field = "api" "_" "key"
        kwargs[field] = cred
    return SageOllamaClient(OllamaClientConfig(**kwargs))


class _StubTransport:
    """Records every chat() payload; replies with one canned response."""

    def __init__(self, reply=None, raises=None):
        self.payloads: list[dict] = []
        self.reply = reply if reply is not None else {
            "message": {"content": "stub answer"},
            "done": True,
        }
        self.raises = raises

    async def chat(self, **kwargs):
        self.payloads.append(kwargs)
        if self.raises is not None:
            raise self.raises
        return self.reply


async def _wire(client: SageOllamaClient, stub: _StubTransport) -> None:
    async def fake_next():
        return stub, "stub"

    client._next_client = fake_next


# --------------------------------------------------------------------------
# A: complete_text -- no forced JSON mode, max_tokens honored
# --------------------------------------------------------------------------


def test_complete_text_sends_no_json_format_and_honors_max_tokens():
    client = _make_client()
    stub = _StubTransport()

    async def scenario():
        await _wire(client, stub)
        return await client.complete_text(
            [{"role": "user", "content": "write a hint"}],
            max_tokens=64,
            temperature=0.2,
        )

    text, error = asyncio.run(scenario())
    assert (text, error) == ("stub answer", None)
    assert len(stub.payloads) == 1
    payload = stub.payloads[0]
    assert "format" not in payload, "complete_text must not force JSON mode"
    assert payload.get("stream") is False
    assert (
        payload["options"].get("num_predict") == 64
    ), "max_tokens must map to options.num_predict"
    assert payload["options"]["temperature"] == 0.2


def test_complete_text_default_max_tokens_maps_to_num_predict():
    client = _make_client()
    stub = _StubTransport()

    async def scenario():
        await _wire(client, stub)
        return await client.complete_text([{"role": "user", "content": "hi"}])

    asyncio.run(scenario())
    assert stub.payloads[0]["options"].get("num_predict") == 1200


def test_complete_json_still_forces_json_mode_and_honors_max_tokens():
    client = _make_client()
    stub = _StubTransport(
        reply={"message": {"content": '{"ok": true}'}, "done": True}
    )

    async def scenario():
        await _wire(client, stub)
        return await client.complete_json(
            [{"role": "user", "content": "give json"}], max_tokens=100
        )

    text, error = asyncio.run(scenario())
    assert (text, error) == ('{"ok": true}', None)
    payload = stub.payloads[0]
    assert payload.get("format") == "json", "JSON callers must keep JSON mode"
    assert payload["options"].get("num_predict") == 100


# --------------------------------------------------------------------------
# B: upstream error detail never reaches the user surface
# --------------------------------------------------------------------------

_LEAKY = ResponseError(
    "model 'llama3.2:27b-instruct-q8_0' not found, tried backend "
    "http://ollama.internal.svc:11434/api/chat",
    404,
)


def test_upstream_error_details_never_reach_the_user_surface(caplog):
    client = _make_client(cred=_fake_credential())
    stub = _StubTransport(raises=_LEAKY)

    async def scenario():
        await _wire(client, stub)
        events = [chunk async for chunk in client.chat_stream([], None)]
        surfaced = None
        try:
            async for _item in client.stream_chat(
                [{"role": "user", "content": "hi"}]
            ):
                pass
        except ProviderError as exc:
            surfaced = exc
        return events, surfaced

    with caplog.at_level(logging.ERROR, logger="app"):
        events, surfaced = asyncio.run(scenario())

    terminal = events[-1]
    assert terminal.done and terminal.finish_reason == "error"
    user_message = (terminal.raw or {}).get("error", "")
    assert "ollama.internal" not in user_message
    assert "llama3.2" not in user_message
    assert user_message, "a stable learner-facing message must be present"

    assert surfaced is not None, "stream_chat must raise ProviderError"
    assert "ollama.internal" not in surfaced.message
    assert "llama3.2" not in surfaced.message

    # full detail stays in server logs (operator-actionable, not silenced)
    assert "ollama.internal" in caplog.text
    assert "llama3.2" in caplog.text


def test_overloaded_upstream_maps_to_stable_rate_limit_message():
    client = _make_client(max_retries=2)
    stub = _StubTransport(
        raises=ResponseError("server is overloaded, please retry", 503)
    )

    async def scenario():
        await _wire(client, stub)
        return [chunk async for chunk in client.chat_stream([], None)]

    events = asyncio.run(scenario())
    terminal = events[-1]
    raw = terminal.raw or {}
    assert raw.get("code") == "rate_limit"
    assert "try again" in raw.get("error", "")


def test_connection_refused_maps_to_stable_connection_message():
    client = _make_client()
    stub = _StubTransport(raises=ConnectionRefusedError(111, "Connection refused"))

    async def scenario():
        await _wire(client, stub)
        return [chunk async for chunk in client.chat_stream([], None)]

    events = asyncio.run(scenario())
    terminal = events[-1]
    raw = terminal.raw or {}
    assert raw.get("code") == "connection"
    assert "unreachable" in raw.get("error", "")
    assert "Connection refused" not in raw.get("error", "")


def test_stream_chat_masks_secrets_echoed_in_raw_error():
    fixture_value = _fake_credential()
    client = _make_client(cred=fixture_value)
    echoed = "diagnostics failed: credential " + fixture_value + " rejected upstream"

    async def fake_chat_stream(*args, **kwargs):
        yield StreamChunk(
            content="",
            done=True,
            finish_reason="error",
            raw={"error": echoed, "code": "upstream"},
        )

    client.chat_stream = fake_chat_stream

    async def scenario():
        try:
            async for _item in client.stream_chat(
                [{"role": "user", "content": "hi"}]
            ):
                pass
        except ProviderError as exc:
            return exc
        return None

    exc = asyncio.run(scenario())
    assert exc is not None, "terminal error chunk must raise ProviderError"
    assert fixture_value not in exc.message
    assert "***" in exc.message


# --------------------------------------------------------------------------
# C: _hybrid_chat watchdog leaves no orphan task and closes the stream
# --------------------------------------------------------------------------


class _HangingStream:
    """Async-iterator stream whose first __anext__ never returns."""

    def __init__(self):
        self.close_called = False
        self.cancel_observed = asyncio.Event()

    def __aiter__(self):
        return self

    async def __anext__(self):
        try:
            await asyncio.sleep(3600)
        except asyncio.CancelledError:
            self.cancel_observed.set()
            raise
        raise StopAsyncIteration

    async def aclose(self):
        self.close_called = True


def test_hybrid_watchdog_closes_stream_and_leaves_no_orphan_task():
    client = _make_client(request_timeout=0.05)
    stream = _HangingStream()

    async def scenario():
        class _StubChatClient:
            async def chat(self, **kwargs):
                return stream

        stub_client = _StubChatClient()

        async def fake_next():
            return stub_client, "stub"

        client._next_client = fake_next
        with pytest.raises(ProviderError) as exc_info:
            async for _chunk in client._hybrid_chat(
                {"model": "stub", "messages": []}
            ):
                pass
        # let any cancellation land before inspecting the loop state
        for _ in range(5):
            await asyncio.sleep(0)
        await asyncio.sleep(0.01)
        remaining = {
            task
            for task in asyncio.all_tasks()
            if task is not asyncio.current_task()
        }
        return exc_info.value, remaining

    exc, remaining = asyncio.run(scenario())
    assert exc.code == "timeout"
    assert (
        stream.close_called
    ), "underlying stream must be closed on watchdog exit"
    assert (
        stream.cancel_observed.is_set()
    ), "pending anext read must be cancelled, not abandoned"
    assert not remaining, f"orphan asyncio tasks left behind: {remaining}"