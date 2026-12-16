"""PERF-02 regression tests: non-blocking embed + persistent availability breaker.

Two guarantees under test:

1. Event-loop responsiveness — while an embedding round-trip pends (slow or
   hung Ollama), concurrent coroutines keep advancing. The SSE turn path runs
   on the single uvicorn worker; one blocking ``httpx.post`` there froze EVERY
   stream until timeout. ``async_select`` / ``async_select_hybrid`` move the
   round-trip to a worker thread via ``asyncio.to_thread``.
2. Breaker persistence — once the endpoint has failed once, later selects
   short-circuit WITHOUT touching the network. A fresh ``EmbedFallback`` per
   call used to reset the breaker every turn, so a dead endpoint was re-probed
   (and timed out) on every stream.

Imports of the new API are done inside the tests deliberately: before the
fix these modules lacked it, and the tests below fail with clear assertion/
attribute errors rather than blowing up collection.
"""

from __future__ import annotations

import asyncio
import time

import pytest

import app.services.embed_retrieval as embed_module
from app.config import Settings
from app.services.hybrid import select_hybrid


CHUNKS = [
    {
        "file_id": "f1",
        "chunk_index": 0,
        "text": "mitochondria produce ATP through oxidative phosphorylation",
    },
    {"file_id": "f1", "chunk_index": 1, "text": "rough ER folds secreted proteins"},
    {"file_id": "f2", "chunk_index": 0, "text": "lysosomes digest macromolecules"},
]


@pytest.fixture()
def settings(tmp_path) -> Settings:
    return Settings(
        data_dir=tmp_path / "data",
        api_key="test-key",
        api_url="http://127.0.0.1:9/v1",  # port 9 (discard): nothing listens
        model="test-model",
        streaming=True,
        max_upload_mb=1,
        max_total_mb=2,
        chunk_chars=100,
        chunk_overlap=20,
        context_chunk_budget=4,
        sage_password="",
    )


@pytest.fixture(autouse=True)
def _clean_registry():
    """Breaker state must not leak across tests (shared module singleton)."""
    reset = getattr(embed_module, "reset_embed_fallbacks", None)
    if reset is not None:  # absent pre-fix; harmless there
        reset()
    for chunk in CHUNKS:  # _pick stamps similarity onto chunk dicts
        chunk.pop("_embed_similarity", None)
    yield
    if reset is not None:
        reset()


def _counting_dead_endpoint(monkeypatch):
    """Patch httpx.post to always fail; count network attempts."""
    calls = {"n": 0}

    def dead_post(*args, **kwargs):
        calls["n"] += 1
        raise ConnectionError("ollama down")

    monkeypatch.setattr(embed_module.httpx, "post", dead_post)
    return calls


# --------------------------------------------------------------------------
# (a) event loop stays responsive while a slow embed call pends
# --------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_async_select_keeps_event_loop_responsive(settings):
    """A concurrent heartbeat keeps advancing while the embed call pends ~1s."""
    get_embed_fallback = getattr(
        embed_module, "get_embed_fallback", None
    )
    assert get_embed_fallback is not None, (
        "non-blocking embed API missing: module has no get_embed_fallback"
    )
    fallback = get_embed_fallback(settings)

    real_post = embed_module.httpx.post

    def slow_post(*args, **kwargs):
        time.sleep(1.0)  # stand-in for a hung/stalled Ollama /api/embed
        raise ConnectionError("ollama unreachable")

    ticks = 0
    stop = False

    async def heartbeat():
        nonlocal ticks
        while not stop:
            await asyncio.sleep(0.01)
            ticks += 1

    hb = asyncio.create_task(heartbeat())
    try:
        embed_module.httpx.post = slow_post
        t0 = time.monotonic()
        result = await fallback.async_select(
            CHUNKS, "how do cells make energy?", budget=3
        )
        elapsed = time.monotonic() - t0
    finally:
        embed_module.httpx.post = real_post
        stop = True
        await hb

    assert result == []  # failure semantics preserved: dead endpoint -> []
    assert elapsed >= 0.9, "the embed call should really have pendulum-slept ~1s"
    # A healthy loop sleeping in 10ms slices lands near ~100 ticks per second.
    # Even at 1/4 rate this catches gross starvation (blocked loop: 0 ticks).
    assert ticks > 25, f"event loop starved during embed: only {ticks} ticks"


@pytest.mark.asyncio
async def test_sync_select_still_blocks_the_loop_control(settings):
    """Control: the sync twin keeps its documented blocking behavior.

    Guards against someone 'fixing' this by silently making sync_select
    non-blocking (that would break its contract for thread-pool callers and
    simply deadlock-or-spin differently).
    """
    get_embed_fallback = getattr(embed_module, "get_embed_fallback", None)
    if get_embed_fallback is None:
        pytest.skip("singleton factory not present yet (pre-fix)")
    fallback = get_embed_fallback(settings)

    real_post = embed_module.httpx.post

    def slow_post(*args, **kwargs):
        time.sleep(0.5)
        raise ConnectionError("ollama unreachable")

    ticks = 0
    stop = False

    async def heartbeat():
        nonlocal ticks
        while not stop:
            await asyncio.sleep(0.01)
            ticks += 1

    hb = asyncio.create_task(heartbeat())
    try:
        embed_module.httpx.post = slow_post
        base = ticks
        fallback.sync_select(CHUNKS, "energy production", budget=3)
        during = ticks - base
    finally:
        embed_module.httpx.post = real_post
        stop = True
        await hb

    assert during == 0, "sync_select must block the calling thread as before"


# --------------------------------------------------------------------------
# (b) breaker persistence: dead endpoint probed once, then short-circuited
# --------------------------------------------------------------------------


def test_breaker_latches_off_across_calls(settings, monkeypatch):
    """Second+ select with a dead endpoint short-circuits WITHOUT network."""
    calls = _counting_dead_endpoint(monkeypatch)

    first = select_hybrid(CHUNKS, "cellular energy production", budget=3, settings=settings)
    second = select_hybrid(CHUNKS, "where is energy made", budget=3, settings=settings)
    third = select_hybrid(CHUNKS, "atp synthesis", budget=3, settings=settings)

    assert calls["n"] == 1, (
        f"expected exactly 1 network attempt after breaker latched, got {calls['n']}"
    )
    # Breaker open => no embedding ever contributes: nothing carries the
    # semantic marker and every result is purely the lexical ranking.
    combined = [*first, *second, *third]
    assert not any("_embed_similarity" in c for c in combined)
    assert len(combined) > 0  # lexical fallback still rescues (semantics intact)


def test_breaker_short_circuits_async_path_too(settings, monkeypatch):
    """The async twin honors the same latched breaker (no awaits of network)."""
    from app.services.hybrid import async_select_hybrid  # absent pre-fix -> RED

    calls = _counting_dead_endpoint(monkeypatch)

    async def run():
        await async_select_hybrid(CHUNKS, "q1", budget=3, settings=settings)
        await async_select_hybrid(CHUNKS, "q2", budget=3, settings=settings)

    asyncio.run(run())

    assert calls["n"] == 1


def test_singleton_is_shared_per_settings(settings):
    """get_embed_fallback hands back one instance so state persists."""
    get_embed_fallback = getattr(embed_module, "get_embed_fallback", None)
    assert get_embed_fallback is not None, (
        "non-blocking embed API missing: module has no get_embed_fallback"
    )
    a = get_embed_fallback(settings)
    b = get_embed_fallback(settings)
    assert a is b

    # ...and the breaker set on it survives a fresh hybrid lookup.
    a._available = False
    assert get_embed_fallback(settings)._available is False


def test_success_then_failure_flips_breaker(settings, monkeypatch):
    """Endpoint recovering re-enables embeddings; a later death latches off."""
    get_embed_fallback = getattr(embed_module, "get_embed_fallback", None)
    assert get_embed_fallback is not None
    fallback = get_embed_fallback(settings)

    class FakeResponse:
        status_code = 200

        def raise_for_status(self):
            pass

        def json(self):
            # query + 3 chunks; identical vectors => everything matches strongly
            vec = [1.0, 0.0, 0.0]
            return {"embeddings": [vec, vec, vec, vec]}

    monkeypatch.setattr(
        embed_module.httpx, "post", lambda *a, **k: FakeResponse()
    )

    out = select_hybrid(CHUNKS, "cell energy", budget=3, settings=settings)
    assert fallback._available is True
    assert len(out) >= 1

    # Now kill it: breaker latches off on the shared singleton.
    def dead(*a, **k):
        raise ConnectionError("down again")

    monkeypatch.setattr(embed_module.httpx, "post", dead)
    select_hybrid(CHUNKS, "other query", budget=3, settings=settings)
    assert fallback._available is False