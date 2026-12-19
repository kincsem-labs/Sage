"""Sage LLM client core. SageOllamaClient, a bread-parity Ollama transport plus Sage SSE inflight bookkeeping and compat wrappers.

Splitting note: ChatAttempt/OllamaClientConfig are kept verbatim in attempt.py/config.py for easy bread parity diffs; helpers live in utils.py; leaked-call stripping in leak_guard.py."
"""
from __future__ import annotations

import asyncio
import json
import logging
import random
import time
from collections.abc import AsyncIterator
from typing import Any

import httpx
from ollama import AsyncClient, ResponseError

from app.config import Settings
from app.errors import PROVIDER_STATUS, GenerationCancelled, ProviderError
from app.logging_setup import mask_secret
from app.llm.base import (
    FinishReason,
    LLMClient,
    LLMMessage,
    LLMUsage,
    StreamChunk,
    ToolCall,
    ToolSchema,
)

from app.llm.client.attempt import ChatAttempt
from app.llm.client.config import OllamaClientConfig
from app.llm.client.leak_guard import _strip_leaked_calls
from app.llm.client.utils import (
    RETRYABLE_STATUS_CODES,
    _FeatureUnsupportedError,
    _coerce_logprobs,
    _compact_model_details,
    _detect_unsupported_feature,
    _dump_sdk_value,
    _get,
    _optional_int,
    _optional_text,
    _parse_arguments,
)

logger = logging.getLogger("app")
_ACLOSE_RACE_MARK = "asynchronous generator is already running"


async def _aclose_stream(stream: Any) -> None:
    """Close a provider stream, tolerating the stop-path aclose race.

    Cancelling an in-flight anext read and immediately closing the same
    async generator surfaces CPython's 'aclose(): asynchronous generator
    is already running' RuntimeError. That exact condition is expected on
    the cancel/stop path and drops to debug; every other close failure
    keeps its warning so real errors are never masked.
    """
    aclose = getattr(stream, "aclose", None)
    if not callable(aclose):
        return
    try:
        await aclose()
    except RuntimeError as exc:
        if _ACLOSE_RACE_MARK in str(exc):
            logger.debug("stream aclose raced an in-flight read; ignored")
        else:
            _log_exc(logger, exc, "core")
    except Exception as _exc:
        _log_exc(logger, _exc, "core")


def _log_exc(logger, exc: BaseException, context: str) -> None:
    """Best-effort failure breadcrumb (audit item R-10). Never raises."""
    try:
        logger.warning("%s: %s: %r", context, type(exc).__name__, exc)
    except Exception:  # pragma: no cover - logging must never throw
        pass

# Stable, learner-facing messages for known upstream conditions. Raw
# upstream error text (internal hosts, model names, status internals,
# echoed credentials) must never reach the browser: turn.py ships
# ProviderError.message unsanitized into SSE. Full detail belongs in the
# server log only.
_STABLE_TIMEOUT_MESSAGE = "The model took too long to respond. Please try again."
_STABLE_CONNECTION_MESSAGE = (
    "The model service is unreachable. Please try again later."
)
_STABLE_BUSY_MESSAGE = "The model is busy right now. Please try again shortly."
_STABLE_GENERIC_MESSAGE = (
    "The model service did not return a usable response. Please try again."
)

# Exponential backoff between transport-retry attempts (audit F7: stacked
# retry layers previously multiplied with NO pause -- a wedged upstream was
# hammered back-to-back). Base ~0.5s doubling per burn-a-retry continue,
# capped so the attempt list cannot outrun the turn wall-clock budget;
# ±jitter keeps concurrent turns hitting the same wedged upstream from
# re-syncing into a lockstep storm. Applied ONLY to the retry `continue`
# paths from #45/#49 (silent-empty, stream-truncated, transport failure);
# the older feature-downgrade and rate-limit continues are unchanged.
_RETRY_BACKOFF_BASE_SECONDS = 0.5
_RETRY_BACKOFF_CAP_SECONDS = 8.0
_retry_rng = random.Random()


def _retry_backoff_seconds(retry_index: int) -> float:
    """Scheduled delay before retry number ``retry_index`` (0-based):
    0.5s, 1s, 2s, 4s, 8s, then capped."""
    return min(
        _RETRY_BACKOFF_BASE_SECONDS * (2**retry_index),
        _RETRY_BACKOFF_CAP_SECONDS,
    )


def _empty_retry_budget(config: Any) -> int:
    """Effective attempt gate for the transient empty-completion class (M3).

    Widening-only: ``max(max_retries, empty_response_max_retries)``. A
    dedicated field below the transport budget (or unset/0 on direct
    dataclass construction) collapses to ``max_retries``, preserving the
    historical shared-budget semantics byte-for-byte for every caller that
    predates the field.
    """
    base = int(getattr(config, "max_retries", 3) or 0)
    dedicated = int(getattr(config, "empty_response_max_retries", 0) or 0)
    return max(base, dedicated)


async def _sleep_retry_backoff(retry_index: int) -> None:
    """Sleep the jittered backoff gap before burning a retry.

    Jitter scales the scheduled delay by [0.5, 1.5). Tests replace this
    seam with a recording stub (and pin ``_retry_rng``) so they never
    sleep real seconds. Cancellable like any asyncio wait.
    """
    delay = _retry_backoff_seconds(retry_index)
    factor = 0.5 + _retry_rng.random()
    await asyncio.sleep(delay * factor)


def _classify_provider_failure(exc: BaseException) -> tuple[str, str]:
    """Map an upstream failure to ``(code, learner-safe message)``.

    Raw exception text can carry internal hosts, model names, status
    internals, or echoed credentials, and turn.py ships ProviderError
    messages straight into SSE. Only the fixed messages below may reach
    the browser; the full detail is logged server-side by the caller.
    """
    if isinstance(exc, ProviderError):
        # constructed in-process with stable wording; keep its classification
        return exc.code, exc.message
    name = type(exc).__name__.lower()
    text = str(exc).lower()
    if isinstance(exc, ResponseError):
        status = getattr(exc, "status_code", None)
        if (
            status in (429, 503)
            or "rate limit" in text
            or "overload" in text
            or "busy" in text
        ):
            return "rate_limit", _STABLE_BUSY_MESSAGE
        if status == 504 or "timed out" in text or "timeout" in text:
            return "timeout", _STABLE_TIMEOUT_MESSAGE
        if status == 502 or "bad gateway" in text:
            return "connection", _STABLE_CONNECTION_MESSAGE
        return "upstream", _STABLE_GENERIC_MESSAGE
    if (
        isinstance(exc, asyncio.TimeoutError)
        or isinstance(exc, httpx.TimeoutException)
        or "timeout" in name
    ):
        return "timeout", _STABLE_TIMEOUT_MESSAGE
    if (
        isinstance(exc, (OSError, ConnectionError))
        or isinstance(exc, httpx.TransportError)
        or "connect" in name
        or "network" in name
    ):
        return "connection", _STABLE_CONNECTION_MESSAGE
    return "upstream", _STABLE_GENERIC_MESSAGE


class SageOllamaClient(LLMClient):
    """Bread-identical Ollama client plus Sage SSE inflight bookkeeping."""

    def __init__(self, config: OllamaClientConfig | Settings | None = None, settings: Settings | None = None) -> None:
        # Accept either OllamaClientConfig or raw Settings (compat: get_llm_client passes Settings)
        if isinstance(config, Settings) or (config is None and settings is not None):
            actual_settings = config if isinstance(config, Settings) else settings  # type: ignore
            assert actual_settings is not None
            config = OllamaClientConfig.from_settings(actual_settings)
        elif config is None:
            # Fallback for tests that construct via __new__ and set attributes manually
            raise TypeError("SageOllamaClient requires a config or Settings")
        self.config = config
        backends = config.all_backends()
        if not backends:
            backends = [(config.host, config.api_key)]
        self._backends = backends
        self._clients: list[AsyncClient] = []
        self._client_labels: list[str] = []
        for host, key in backends:
            self._clients.append(self._build_client(host, key))
            label = f"{host} (key …{key[-4:]})" if len(backends) > 1 and key else host
            self._client_labels.append(label)
        self._rr_index = 0
        self._rr_lock = asyncio.Lock()
        self._status_lock = asyncio.Lock()
        self._status_cache: dict[str, Any] | None = None
        self._status_cache_at = 0.0
        self.bot: Any = None
        # Sage SSE inflight (session_id → {event, active}), kept here so turn.py
        # can call llm.begin_inflight / is_inflight even though bread has no such concept.
        self._inflight: dict[str, dict] = {}
        self._probe_cache: tuple[float, tuple[bool, str]] | None = None

    @classmethod
    def from_settings(cls, settings: Settings) -> "SageOllamaClient":
        return cls(OllamaClientConfig.from_settings(settings))

    # -- Sage inflight compat (used by SessionService.turn) --
    def begin_inflight(self, session_id: str) -> asyncio.Event:
        # Always mint a FRESH entry+Event for each turn. A cancelled
        # predecessor leaves its entry behind until its (possibly still
        # stalled) finally runs end_inflight; handing that same, already-set
        # Event to a successor turn made the new turn raise
        # GenerationCancelled on its first chunk -- stopping one generation
        # poisoned the next one.
        entry: dict[str, Any] = {"event": asyncio.Event(), "active": True}
        try:
            entry["owner"] = asyncio.current_task()
        except RuntimeError:
            # no running loop (sync/test callers): ownership stays untracked
            entry["owner"] = None
        self._inflight[session_id] = entry
        return entry["event"]

    def end_inflight(self, session_id: str) -> None:
        entry = self._inflight.get(session_id)
        if entry is None:
            return
        # Only the task that began this turn may retire it. A cancelled turn
        # that is still unwinding (stalled read, nested tool call) must not
        # pop the bookkeeping of a NEWER turn that already superseded its
        # entry; untracked owners (sync callers) keep the old pop-anyway
        # behaviour so plain begin/end pairs still clean up.
        owner = entry.get("owner")
        if owner is None:
            self._inflight.pop(session_id, None)
            return
        try:
            current = asyncio.current_task()
        except RuntimeError:
            current = None
        if current is owner:
            self._inflight.pop(session_id, None)

    def is_inflight(self, session_id: str) -> bool:
        entry = self._inflight.get(session_id)
        return bool(entry and entry.get("active"))

    def get_inflight_event(self, session_id: str) -> asyncio.Event | None:
        entry = self._inflight.get(session_id)
        return entry["event"] if entry else None

    def cancel_inflight(self, session_id: str) -> None:
        entry = self._inflight.get(session_id)
        if entry:
            entry["active"] = False
            entry["event"].set()
            try:
                logger.info("cancellation requested for session %s", session_id)
            except Exception as _exc:
                _log_exc(logger, _exc, 'core')

    @property
    def model(self) -> str:
        return self.config.model

    def _build_client(self, host: str, api_key: str) -> AsyncClient:
        kwargs: dict[str, Any] = {"host": host, "timeout": self.config.request_timeout}
        if api_key:
            kwargs["headers"] = {"Authorization": f"Bearer {api_key}"}
        return AsyncClient(**kwargs)

    async def _next_client(self) -> tuple[AsyncClient, str]:
        if len(self._clients) == 1:
            return self._clients[0], self._client_labels[0]
        async with self._rr_lock:
            idx = self._rr_index % len(self._clients)
            self._rr_index += 1
            return self._clients[idx], self._client_labels[idx]

    async def check_connection(self) -> bool:
        client, _label = await self._next_client()
        try:
            await client.list()
            return True
        except Exception as exc:
            try:
                logger.error(f"Ollama connection check failed: type={type(exc).__name__} error={exc!r}")
            except Exception as _exc:
                _log_exc(logger, _exc, 'core')
            return False

    async def close(self) -> None:
        for client in self._clients:
            try:
                await client.close()
            except Exception as _exc:
                _log_exc(logger, _exc, 'core')

    # -- canonical bread API: chat_stream(LLMMessage/ToolSchema → StreamChunk) --
    def chat_stream(
        self,
        messages: list[LLMMessage],
        tools: list[ToolSchema] | None = None,
        model: str | None = None,
        images: list[str] | None = None,
        **kwargs: Any,
    ) -> AsyncIterator[StreamChunk]:
        return self._chat_stream_generator(messages, tools, model, images, kwargs)

    async def _chat_stream_generator(
        self,
        messages: list[LLMMessage],
        tools: list[ToolSchema] | None,
        model: str | None,
        images: list[str] | None,
        kwargs: dict[str, Any],
    ) -> AsyncIterator[StreamChunk]:
        if not hasattr(self, "config") or getattr(self, "config", None) is None:
            # Test harness constructs via __new__ and only sets _settings.
            # Force streaming=True: these clients exercise the stream path explicitly.
            try:
                from app.config import Settings as _S
                _settings = getattr(self, "_settings", None) or _S(api_key="test-key")
                cfg = OllamaClientConfig.from_settings(_settings)  # type: ignore
                cfg.streaming = True
                self.config = cfg
            except Exception:
                self.config = OllamaClientConfig(host="http://localhost", model="test", streaming=True)  # type: ignore
        target_model = model or self.config.model
        force_images = bool(kwargs.get("force_images", False))
        has_message_images = any(message.images for message in messages)
        attempt = ChatAttempt(
            use_tools=bool(tools),
            use_think=bool(self.config.thinking or self.config.thinking_level.strip()),
            use_images=(bool(images) or has_message_images)
            and (self.config.image_processing_enabled or force_images),
            use_format="format" in kwargs,
            use_logprobs=self.config.logprobs or "logprobs" in kwargs or "top_logprobs" in kwargs,
        )
        last_error: Exception | None = None
        yielded_any_content = False
        silent_empty_done = False
        # M3 transient-empty resilience: the silent-empty class gets a
        # DEDICATED, larger attempt gate (Settings.empty_response_max_retries,
        # default 6 > transport default 3) because limit-suite run 21 measured
        # provider empties as recurring external flakiness -- a legit grading
        # turn must not die on one flake. EVERY OTHER failure class keeps the
        # original ``max_retries`` budget via explicit exhaustion guards below:
        # the old code leaned on natural range termination, which a widened
        # cap would silently stretch into grinding wedged upstreams (F7's
        # whole point). With the dedicated field unset/0 the gate collapses to
        # max_retries: byte-identical pre-M3 semantics for every existing
        # caller. Backoff stays indexed by the attempt number, so pure-class
        # runs pace exactly as before.
        _empty_gate = _empty_retry_budget(self.config)
        for _ in range(_empty_gate):
            if yielded_any_content:
                # a retry after partial text means the consumer has already
                # seen attempt 1's deltas; flag them invalid so buffers clear
                yield StreamChunk(
                    content="",
                    reset=True,
                    finish_reason=None,
                )
                # The invalidation fired: forget the stale content so a run
                # of consecutive silent retries does NOT repeat the reset
                # frame every round (one invalidation, one reset). Fresh
                # content later re-arms the flag and earns its own reset.
                yielded_any_content = False
            try:
                attempt_yielded = False
                attempt_done_seen = False
                async for chunk in self._run_attempt(
                    messages=messages,
                    tools=tools,
                    model=target_model,
                    images=images,
                    attempt=attempt,
                    extra_kwargs=kwargs,
                ):
                    if chunk.content or chunk.tool_calls or chunk.thinking:
                        yielded_any_content = True
                        attempt_yielded = True
                    if chunk.done and not attempt_yielded:
                        # the model finished with zero content, thinking, or
                        # tool calls: a silent empty. end of turn with nothing
                        # to show wedges the learner's UI, so treat it like a
                        # stall and burn one retry on a fresh completion
                        silent_empty_done = True
                        continue
                    silent_empty_done = False
                    yield chunk
                    if chunk.reset:
                        attempt_yielded = True
                    if chunk.done:
                        attempt_done_seen = True
                if silent_empty_done:
                    # the FINAL attempt finished with nothing to show. Burn
                    # retries while any remain; when earlier attempts already
                    # streamed partial text, the loop top emits the reset
                    # marker so consumer buffers clear before the fresh try.
                    # GATE: the dedicated empty-class budget (M3) -- >= the
                    # transport budget always, wider when configured.
                    if _ < _empty_gate - 1:
                        last_error = ProviderError(
                            "upstream",
                            "The model returned an empty response. Retrying.",
                        )
                        # F7: backoff before the next attempt instead of an
                        # immediate hammer-retry (semantics otherwise intact)
                        await _sleep_retry_backoff(_)
                        continue
                    # No retries left and the final attempt was still silent.
                    # Fall through to the terminal error chunk below so the
                    # turn ALWAYS ends with a visible signal -- including
                    # after a reset invalidated earlier partial text. Without
                    # this the generator returned silently: the learner saw
                    # truncated prose, no error, and turn.py persisted
                    # nothing (done with message_id=None).
                    last_error = ProviderError(
                        "upstream",
                        "The model returned an empty response.",
                    )
                    break
                if attempt_done_seen:
                    # clean completion: the done chunk already reached the
                    # consumer above, so the turn ends with its terminal
                    # signal and nothing more to say
                    return
                # the attempt's stream closed WITHOUT ever relaying a done
                # chunk (upstream dropped the connection mid-generation).
                # returning here silently would leave the learner staring at
                # truncated prose with no error -- the same content-loss
                # failure class as the reset bug above. burn a retry while
                # any remain, otherwise end on the terminal error chunk.
                if _ < self.config.max_retries - 1:
                    last_error = ProviderError(
                        "upstream",
                        "The model's stream ended before completion. Retrying.",
                    )
                    # F7: backoff before the next attempt instead of an
                    # immediate hammer-retry (semantics otherwise intact)
                    await _sleep_retry_backoff(_)
                    continue
                last_error = ProviderError(
                    "upstream",
                    "The model's stream ended before completion.",
                )
                break
            except _FeatureUnsupportedError as exc:
                if exc.feature not in attempt.disabled_features():
                    attempt = attempt.without(exc.feature)
                    last_error = exc
                    # M3 scoping: downgrades stay on the ORIGINAL budget;
                    # only the silent-empty class draws on the wide gate.
                    if _ >= self.config.max_retries - 1:
                        break
                    continue
                last_error = exc
                if _ >= self.config.max_retries - 1:
                    break
            except ProviderError as exc:
                # a stalled/aborted stream is retryable: try the next attempt
                # (original budget -- explicit exhaustion guard replaces the
                # natural range termination the wide cap removed)
                last_error = exc
                if _ >= self.config.max_retries - 1:
                    break
                continue
            except ResponseError as exc:
                self._log_upstream_failure(
                    target_model,
                    exc,
                    images=images,
                    tools=tools,
                    think=attempt.use_think,
                )
                feature = _detect_unsupported_feature(str(exc))
                if feature is not None and feature not in attempt.disabled_features():
                    attempt = attempt.without(feature)
                    last_error = exc
                    if _ >= self.config.max_retries - 1:
                        break
                    continue
                if exc.status_code in RETRYABLE_STATUS_CODES:
                    last_error = exc
                    if _ >= self.config.max_retries - 1:
                        break
                    continue
                last_error = exc
                break
            except (OSError, httpx.HTTPError, asyncio.TimeoutError) as exc:
                # transport-level failure (refused, DNS, TLS, socket timeout,
                # broken pipe): classify for the user surface, keep full
                # detail in the server log, and retry while attempts remain.
                self._log_upstream_failure(
                    target_model,
                    exc,
                    images=images,
                    tools=tools,
                    think=attempt.use_think,
                )
                code, message = _classify_provider_failure(exc)
                last_error = ProviderError(code, message)
                if _ < self.config.max_retries - 1:
                    # F7: backoff before hammering a wedged upstream again.
                    # Only when another attempt actually remains -- the final
                    # failure must not pad with a pointless sleep. Retry
                    # accounting (attempts burned, terminal chunk) unchanged.
                    await _sleep_retry_backoff(_)
                    continue
                # original budget spent: fall through to the terminal chunk
                break
        if last_error is not None:
            # terminal chunk is the user-facing boundary: only classified,
            # stable messages travel onward (stream_chat -> turn.py -> SSE).
            # Raw upstream text never leaves the server from this point.
            if isinstance(last_error, ProviderError):
                err_code, err_message = last_error.code, last_error.message
            else:
                err_code, err_message = _classify_provider_failure(last_error)
            yield StreamChunk(
                content="",
                done=True,
                finish_reason="error",
                raw={"error": err_message, "code": err_code},
            )

    async def _run_attempt(
        self,
        messages: list[LLMMessage],
        tools: list[ToolSchema] | None,
        model: str,
        images: list[str] | None,
        attempt: ChatAttempt,
        extra_kwargs: dict[str, Any],
    ) -> AsyncIterator[StreamChunk]:
        ollama_messages = self._build_messages(
            messages,
            images if attempt.use_images else None,
            include_message_images=attempt.use_images,
        )
        tool_dicts = self.build_tool_schemas(tools) if (attempt.use_tools and tools) else None
        request_kwargs: dict[str, Any] = {
            "model": model,
            "messages": ollama_messages,
            "options": self._build_options(),
            "keep_alive": self.config.keep_alive,
        }
        # Hybrid mode (SAGE_STREAMING=false + thinking on): ALWAYS talk to ollama
        # with stream=True, but only relay `thinking` deltas live. Content and
        # tool_calls are buffered until the final chunk so structured tool calls
        # are caught intact. the UI fake-types the finished text afterwards.
        hybrid_thinking = not getattr(self.config, "streaming", True) and attempt.use_think
        if hybrid_thinking:
            request_kwargs["stream"] = True
            stream_response = True
        extra_kwargs = dict(extra_kwargs)
        extra_kwargs.pop("force_images", None)
        temperature = extra_kwargs.pop("temperature", None)
        stream_response = extra_kwargs.pop("stream", self.config.streaming)
        if temperature is not None:
            request_kwargs["options"]["temperature"] = float(temperature)
        max_tokens = extra_kwargs.pop("max_tokens", None)
        if max_tokens is not None:
            # complete_json/complete_text used to accept max_tokens and drop
            # it on the floor; it belongs in options.num_predict on the wire.
            request_kwargs["options"]["num_predict"] = int(max_tokens)
        if attempt.use_tools and tool_dicts:
            request_kwargs["tools"] = tool_dicts
        if attempt.use_think:
            request_kwargs["think"] = self.config.thinking_level.strip() or True
        format_value = extra_kwargs.pop("format", None)
        if attempt.use_format and format_value is not None:
            request_kwargs["format"] = format_value
        if attempt.use_logprobs and (self.config.logprobs or "logprobs" in extra_kwargs):
            request_kwargs["logprobs"] = extra_kwargs.pop("logprobs", self.config.logprobs)
        if attempt.use_logprobs and (
            self.config.top_logprobs > 0 or "top_logprobs" in extra_kwargs
        ):
            request_kwargs["top_logprobs"] = extra_kwargs.pop(
                "top_logprobs", self.config.top_logprobs
            )
        if not attempt.use_logprobs:
            extra_kwargs.pop("logprobs", None)
            extra_kwargs.pop("top_logprobs", None)
        request_kwargs.update(extra_kwargs)

        if hybrid_thinking:
            async for chunk in self._hybrid_chat(request_kwargs):
                yield chunk
        elif stream_response:
            async for chunk in self._stream_chat(request_kwargs):
                yield chunk
        else:
            # non-streaming path: the request can be accepted and then hang
            # forever upstream, so bound the whole call by the watchdog too
            stall_seconds = getattr(self.config, "request_timeout", 120.0)
            try:
                chunk = await asyncio.wait_for(
                    self._single_chat(request_kwargs), timeout=stall_seconds
                )
            except asyncio.TimeoutError:
                raise ProviderError(
                    "timeout",
                    "The model call stalled with no response. Retrying may help.",
                )
            yield chunk

    async def _hybrid_chat(self, request_kwargs: dict[str, Any]) -> AsyncIterator[StreamChunk]:
        """Relay thinking and content deltas LIVE as they arrive.

        The legacy buffered variant (one consolidated thinking chunk + one
        final content chunk) made every reply land in big chunks; the owner
        asked for sentence-per-sentence delivery of both reasoning and
        answer. tool_calls still accumulate across fragments and ride the
        terminal chunk, so structured calls reach the consumer complete.
        """
        client, _label = await self._next_client()
        request_kwargs.pop("stream", None)  # already forced via stream=True below
        stream = await client.chat(stream=True, **request_kwargs)
        content_parts: list[str] = []
        tool_calls: list[ToolCall] = []
        last_done = False
        # Stall watchdog: the stream can hang mid-generation. Mirror
        # _stream_chat's shield/cancel/finally discipline: on timeout cancel
        # the pending read explicitly (wait_for only cancels the shield), and
        # close the underlying stream on EVERY exit path -- timeout, error,
        # or consumer disconnect -- so no orphan task survives and no HTTP
        # stream is left open.
        stall_seconds = getattr(self.config, "request_timeout", 120.0)
        pending: asyncio.Task | None = None
        try:
            aiter = stream.__aiter__()
            while True:
                pending = asyncio.ensure_future(aiter.__anext__())
                try:
                    response = await asyncio.wait_for(
                        asyncio.shield(pending), timeout=stall_seconds
                    )
                except StopAsyncIteration:
                    break
                except asyncio.TimeoutError:
                    pending.cancel()
                    raise ProviderError(
                        "timeout",
                        "The model stream stalled mid-reply. Retrying may help.",
                    )
                message = _get(response, "message")
                think_delta = _get(message, "thinking", "") or ""
                if think_delta:
                    yield StreamChunk(
                        content="",
                        thinking=think_delta,
                        tool_calls=[],
                        done=False,
                        finish_reason=None,
                    )
                content_delta = _get(message, "content", "") or ""
                if content_delta:
                    content_parts.append(content_delta)
                    yield StreamChunk(
                        content=content_delta,
                        thinking="",
                        tool_calls=[],
                        done=False,
                        finish_reason=None,
                    )
                for tc in self._extract_tool_calls(message):
                    tool_calls.append(tc)
                if bool(_get(response, "done", False)):
                    last_done = True
                    break
        finally:
            if pending is not None and not pending.done():
                pending.cancel()
            await _aclose_stream(stream)
        # Terminal chunk: content already shipped as live deltas, so this
        # carries only the accumulated tool_calls + the done signal. Still
        # yielded when the stream closed WITHOUT done (last_done False) so
        # the outer retry ladder sees the truncated-attempt shape exactly
        # like the pre-fix buffered path did.
        final_content = "".join(content_parts)
        yield StreamChunk(
            content="",
            thinking="",
            tool_calls=tool_calls,
            done=last_done,
            finish_reason=self._infer_finish_reason(last_done, tool_calls, final_content),
            raw=None,
        )

    async def _stream_chat(self, request_kwargs: dict[str, Any]) -> AsyncIterator[StreamChunk]:
        # stall watchdog: a cloud stream can accept the request (headers 200)
        # then go silent forever; without this the turn hangs indefinitely.
        # if no chunk arrives within the window, abort the read as retryable.
        stall_seconds = getattr(self.config, "request_timeout", 120.0)
        if hasattr(self, "_client") and not hasattr(self, "_clients"):
            # old-test harness: single fake client stored as _client
            try:
                stream = await self._client.chat(stream=True, **request_kwargs)  # type: ignore
            except Exception:
                raise
            async for response in stream:
                chunk = self._response_to_chunk(response)
                yield chunk
                if chunk.done:
                    return
            return
        client, label = await self._next_client()
        try:
            stream = await client.chat(stream=True, **request_kwargs)
        except Exception:
            raise
        pending: asyncio.Task | None = None
        try:
            aiter = stream.__aiter__()
            while True:
                pending = asyncio.ensure_future(aiter.__anext__())
                try:
                    response = await asyncio.wait_for(asyncio.shield(pending), timeout=stall_seconds)
                except asyncio.TimeoutError:
                    pending.cancel()
                    raise ProviderError(
                        "timeout",
                        "The model stream stalled with no data. Retrying may help.",
                    )
                chunk = self._response_to_chunk(response)
                yield chunk
                if chunk.done:
                    return
        finally:
            if pending is not None and not pending.done():
                pending.cancel()

    async def _single_chat(self, request_kwargs: dict[str, Any]) -> StreamChunk:
        request_kwargs["stream"] = False
        if hasattr(self, "_client") and not hasattr(self, "_clients"):
            try:
                response = await self._client.chat(**request_kwargs)  # type: ignore
            except Exception:
                raise
            return self._response_to_chunk(response)
        client, label = await self._next_client()
        try:
            response = await client.chat(**request_kwargs)
        except Exception:
            raise
        return self._response_to_chunk(response)

    def _build_options(self) -> dict[str, Any]:
        return {
            "num_ctx": self.config.num_ctx,
            "num_thread": self.config.num_threads,
            "temperature": self.config.temperature,
            "top_p": self.config.top_p,
            "top_k": self.config.top_k,
            "repeat_penalty": self.config.repeat_penalty,
        }

    def _build_messages(
        self,
        messages: list[LLMMessage],
        images: list[str] | None,
        include_message_images: bool = True,
    ) -> list[dict[str, Any]]:
        ollama_messages: list[dict[str, Any]] = []
        for index, message in enumerate(messages):
            entry = self._message_to_dict(message, include_images=include_message_images)
            if message.role == "user" and index == len(messages) - 1 and images:
                entry["images"] = list(images)
            ollama_messages.append(entry)
        return ollama_messages

    def _message_to_dict(self, message: LLMMessage, include_images: bool = True) -> dict[str, Any]:
        entry: dict[str, Any] = {"role": message.role}
        if message.content:
            entry["content"] = message.content
        if message.thinking:
            entry["thinking"] = message.thinking
        if include_images and message.images:
            entry["images"] = list(message.images)
        if message.tool_calls:
            entry["tool_calls"] = [
                {"function": {"name": call.name, "arguments": call.arguments}}
                for call in message.tool_calls
            ]
        if message.role == "tool":
            if message.tool_name:
                entry["tool_name"] = message.tool_name
            if message.tool_call_id:
                entry["tool_call_id"] = message.tool_call_id
        return entry

    def _response_to_chunk(self, response: Any) -> StreamChunk:
        message = _get(response, "message")
        content = _get(message, "content", "") or ""
        thinking = _get(message, "thinking", "") or ""
        tool_calls = self._extract_tool_calls(message)
        # If the model leaked a text-form call alongside structured tool_calls, strip it.
        if tool_calls and content:
            content = _strip_leaked_calls(content)
        done = bool(_get(response, "done", False))
        finish_reason = self._infer_finish_reason(done, tool_calls, content)
        usage = LLMUsage(
            model=_optional_text(_get(response, "model")),
            total_duration_ns=_optional_int(_get(response, "total_duration")),
            load_duration_ns=_optional_int(_get(response, "load_duration")),
            prompt_eval_count=_optional_int(_get(response, "prompt_eval_count")),
            prompt_eval_duration_ns=_optional_int(_get(response, "prompt_eval_duration")),
            eval_count=_optional_int(_get(response, "eval_count")),
            eval_duration_ns=_optional_int(_get(response, "eval_duration")),
            logprobs=_coerce_logprobs(_get(response, "logprobs")),
        )
        has_usage = any(
            value is not None
            for value in (
                usage.model,
                usage.total_duration_ns,
                usage.load_duration_ns,
                usage.prompt_eval_count,
                usage.prompt_eval_duration_ns,
                usage.eval_count,
                usage.eval_duration_ns,
            )
        ) or bool(usage.logprobs)
        raw = None
        if self.config.debug_raw:
            try:
                raw = response.model_dump() if hasattr(response, "model_dump") else dict(response)
            except Exception:
                raw = None
        return StreamChunk(
            content=content,
            thinking=thinking,
            tool_calls=tool_calls,
            done=done,
            finish_reason=finish_reason,
            usage=usage if has_usage else None,
            raw=raw,
        )

    def _extract_tool_calls(self, message: Any) -> list[ToolCall]:
        raw_calls = _get(message, "tool_calls")
        if not raw_calls:
            return []
        calls: list[ToolCall] = []
        for index, raw_call in enumerate(raw_calls):
            function = _get(raw_call, "function")
            if function is None:
                continue
            name = _get(function, "name", "") or ""
            if not name:
                continue
            arguments = _get(function, "arguments", {}) or {}
            if isinstance(arguments, str):
                arguments = _parse_arguments(arguments)
            elif not isinstance(arguments, dict):
                arguments = {}
            call_id = _get(raw_call, "id", "") or f"call_{index + 1}"
            calls.append(ToolCall(id=call_id, name=name, arguments=arguments))
        return calls

    def _infer_finish_reason(
        self,
        done: bool,
        tool_calls: list[ToolCall],
        content: str,
    ) -> FinishReason | None:
        if not done:
            return None
        if tool_calls:
            return "tool_calls"
        if not content:
            return "length"
        return "stop"

    def _log_upstream_failure(
        self,
        model: str,
        exc: BaseException,
        images: list[str] | None = None,
        tools: list[ToolSchema] | None = None,
        think: bool = False,
    ) -> None:
        """Full upstream failure detail goes to the SERVER LOG only.

        The terminal StreamChunk / ProviderError built from this failure
        carries just the classified stable message; the raw exception text
        (internal hosts, model names, echoed credentials) is recorded here
        so operators keep something actionable without leaking upstream.
        """
        try:
            logger.error(
                "LLM upstream failure: model=%s type=%s error=%r",
                model,
                type(exc).__name__,
                exc,
            )
        except Exception as _exc:
            _log_exc(logger, _exc, 'core')
        self._record_error_event(model, exc, images=images, tools=tools, think=think)

    def _configured_secrets(self) -> list[str]:
        """Every credential this client may send upstream (for masking)."""
        secrets: list[str] = []
        config = getattr(self, "config", None)
        candidates: list[Any] = []
        if config is not None:
            candidates.append(getattr(config, "api_key", ""))
            candidates.extend(getattr(config, "api_keys", None) or [])
            for entry in getattr(config, "backends", None) or []:
                try:
                    candidates.append(entry[1])
                except Exception as _exc:
                    _log_exc(logger, _exc, 'core')
        for entry in getattr(self, "_backends", None) or []:
            try:
                candidates.append(entry[1])
            except Exception as _exc:
                _log_exc(logger, _exc, 'core')
        for value in candidates:
            if value and value not in secrets:
                secrets.append(value)
        return secrets

    def _mask_upstream_detail(self, text: str) -> str:
        """Scrub any configured credential echoed in upstream error text."""
        for secret in self._configured_secrets():
            masked = mask_secret(text, secret)
            if masked is not None:
                text = masked
        return text

    def _record_error_event(
        self,
        model: str,
        exc: BaseException,
        images: list[str] | None = None,
        tools: list[ToolSchema] | None = None,
        think: bool = False,
    ) -> None:
        bot = getattr(self, "bot", None)
        log_event = getattr(bot, "log_event", None)
        if not callable(log_event):
            return
        status_code = getattr(exc, "status_code", None)
        error_body = getattr(exc, "error", None)
        try:
            log_event(
                "error",
                f"LLM error: type={type(exc).__name__} error={exc!r}",
                source="ollama",
                model=model,
                status_code=status_code,
                error_body=error_body,
                had_images=bool(images),
                had_tools=bool(tools),
                had_think=think,
            )
        except Exception as _exc:
            _log_exc(logger, _exc, 'core')

    # -- Sage-compat wrappers (dict messages/tools → StreamChunk events) --
    @staticmethod
    def _dict_to_llm_messages(messages: list[dict]) -> list[LLMMessage]:
        out: list[LLMMessage] = []
        for m in messages:
            role = m.get("role", "user")
            if role not in ("system", "user", "assistant", "tool"):
                role = "user"
            tool_calls: list[ToolCall] = []
            for c in (m.get("tool_calls") or []):
                fn = c.get("function") or {}
                name = fn.get("name") or ""
                if not name:
                    continue
                args = fn.get("arguments", {})
                if isinstance(args, str):
                    try:
                        args = json.loads(args) if args.strip() else {}
                    except Exception:
                        args = {}
                tool_calls.append(ToolCall(id=c.get("id") or f"call_{len(tool_calls)+1}", name=name, arguments=args if isinstance(args, dict) else {}))
            out.append(LLMMessage(
                role=role,  # type: ignore
                content=m.get("content") or "",
                images=list(m.get("images") or []),
                tool_calls=tool_calls,
                tool_call_id=m.get("tool_call_id"),
                tool_name=m.get("tool_name"),
            ))
        return out

    @staticmethod
    def _dict_to_tool_schemas(tools: list[dict] | None) -> list[ToolSchema] | None:
        if not tools:
            return None
        out: list[ToolSchema] = []
        for t in tools:
            fn = t.get("function") or t
            name = fn.get("name") or ""
            if not name:
                continue
            out.append(ToolSchema(name=name, description=fn.get("description") or "", parameters=fn.get("parameters") or {"type": "object", "properties": {}}))
        return out or None

    async def stream_chat(
        self,
        messages: list[dict],
        *,
        max_tokens: int = 1500,
        temperature: float = 0.3,
        session_id: str | None = None,
        cancel_event: asyncio.Event | None = None,
        tools: list[dict] | None = None,
    ):
        """Sage's turn.py calls this. Mirrors old client's as_events contract:
        yield plain strings when tools is None, dict events when tools is set."""
        llm_messages = self._dict_to_llm_messages(messages)
        tool_schemas = self._dict_to_tool_schemas(tools)
        as_events = tools is not None
        async for chunk in self.chat_stream(llm_messages, tool_schemas, temperature=temperature):
            if cancel_event is not None and cancel_event.is_set():
                raise GenerationCancelled("Generation cancelled by the user or a client disconnect.")
            if getattr(chunk, "reset", False):
                # upstream restarted after a stall: discard attempt 1's text
                yield {"type": "reset"}
                continue
            # Reasoning streams live: every thinking delta forwarded as it arrives
            if chunk.thinking:
                yield {"type": "thinking", "thinking": chunk.thinking}
            if chunk.tool_calls:
                # Pre-tool text: the model's short lead-in sentence ("Let me check...").
                # Emit it BEFORE the tool_call event so the UI shows text → tool activity.
                pre_text = _strip_leaked_calls(chunk.content or "")
                if pre_text.strip():
                    yield {"type": "delta", "delta": pre_text} if as_events else pre_text
                for tc in chunk.tool_calls:
                    raw = [{"id": tc.id, "type": "function", "function": {"name": tc.name, "arguments": json.dumps(tc.arguments)}}]
                    yield {
                        "type": "tool_call",
                        "id": tc.id,
                        "name": tc.name,
                        "arguments": tc.arguments,
                        "raw_tool_calls": raw,
                        "assistant_content": pre_text or None,
                    }
            elif chunk.content:
                cleaned = _strip_leaked_calls(chunk.content)
                if not cleaned:
                    continue
                if as_events:
                    yield {"type": "delta", "delta": cleaned}
                else:
                    yield cleaned
            if chunk.done and chunk.finish_reason == "error":
                # User-facing boundary: scrub any configured credential the
                # upstream may have echoed back in its error text before the
                # message rides turn.py's SSE into the browser. Full detail
                # was already recorded server-side in _log_upstream_failure.
                raw = chunk.raw if isinstance(chunk.raw, dict) else {}
                err_text = self._mask_upstream_detail(
                    str(raw.get("error") or "upstream error")
                )
                raw_code = raw.get("code")
                provider_code = raw_code if raw_code in PROVIDER_STATUS else "upstream"
                raise ProviderError(provider_code, err_text)

    async def complete_json(
        self,
        messages: list[dict],
        *,
        max_tokens: int = 1200,
        temperature: float = 0.1,
    ) -> tuple[str | None, str | None]:
        llm_messages = self._dict_to_llm_messages(messages)
        # Use single (non-stream) path with format=json, like bread's generate helpers.
        collected = ""
        async for chunk in self.chat_stream(llm_messages, None, max_tokens=max_tokens, temperature=temperature, format="json", stream=False):  # type: ignore
            collected += chunk.content or ""
            if chunk.done:
                break
        text = collected.strip() if collected else None
        # Strip leaked markup even from JSON path (shouldn't happen, but cheap)
        if text:
            text = _strip_leaked_calls(text)
        return (text, None) if text else (None, "empty_response")

    async def complete_text(
        self,
        messages: list[dict],
        *,
        max_tokens: int = 1200,
        temperature: float = 0.1,
    ) -> tuple[str | None, str | None]:
        """Prose completions: same contract as complete_json but WITHOUT
        forced JSON mode, and max_tokens reaches the wire as
        options.num_predict (complete_json silently dropped it). Genuine
        JSON callers keep complete_json; free-text callers (titles, hint
        ladders, fallback prose) belong here."""
        llm_messages = self._dict_to_llm_messages(messages)
        collected = ""
        async for chunk in self.chat_stream(llm_messages, None, max_tokens=max_tokens, temperature=temperature, stream=False):  # type: ignore
            collected += chunk.content or ""
            if chunk.done:
                break
        text = collected.strip() if collected else None
        if text:
            text = _strip_leaked_calls(text)
        return (text, None) if text else (None, "empty_response")

    async def quick_probe(self) -> tuple[bool, str]:
        # Cached reachability probe (bread doesn't have this; sage's health check uses it)
        import time as _time
        now = _time.monotonic()
        if self._probe_cache and now - self._probe_cache[0] < 30:
            return self._probe_cache[1]
        ok = await self.check_connection()
        result: tuple[bool, str] = (ok, "ok" if ok else "ollama unreachable")
        self._probe_cache = (now, result)
        return result


# Back-compat alias. turn.py and tests import LLMClient
LLMClient = SageOllamaClient

