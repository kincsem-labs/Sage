"""Local embedding fallback for retrieval.

When keyword scoring selects nothing (paraphrased queries, vocabulary
mismatch), chunks and query are embedded via a local Ollama embedding
model and matched by cosine similarity. Purely additive: keyword hits
always win; embeddings only rescue misses.

Two invariants the callers depend on (PERF-02):

- The embedding HTTP round-trip is the only slow thing here. ``async_select``
  / ``async_select_hybrid`` therefore run it via ``asyncio.to_thread`` so the
  event loop — and every concurrent SSE stream on the single uvicorn worker —
  keeps advancing while the endpoint is slow or hung. Sync callers keep the
  original blocking ``sync_select`` signature.
- Availability is latched on a process-wide singleton (``get_embed_fallback``).
  Building a fresh ``EmbedFallback`` per turn used to reset the breaker every
  time, so a dead Ollama endpoint got re-probed (and timed out) on every
  single stream. Once one round-trip fails, later calls short-circuit to the
  lexical path without touching the network.
"""

from __future__ import annotations

import asyncio
import math
import threading
from typing import Any

import httpx

from app.config import Settings

_DEFAULT_EMBED_MODEL = "all-minilm"
_TIMEOUT_SECONDS = 20.0


def _cosine(a: list[float], b: list[float]) -> float:
    dot = sum(x * y for x, y in zip(a, b))
    na = math.sqrt(sum(x * x for x in a))
    nb = math.sqrt(sum(y * y for y in b))
    if na == 0.0 or nb == 0.0:
        return 0.0
    return dot / (na * nb)


def _embed_url_for(settings: Settings) -> str:
    # the embedding fallback must follow the configured inference host; it
    # was hardcoded to localhost:11434, so under compose or the brot proxy
    # it always failed silently and production ran lexical-only.
    base = (settings.api_url or "").strip().rstrip("/")
    if base.endswith("/v1"):
        base = base[: -len("/v1")]
    return f"{base}/api/embed" if base else "http://localhost:11434/api/embed"


class EmbedFallback:
    """Cosine-similarity rescue pass backed by a local embedding model."""

    def __init__(self, settings: Settings) -> None:
        self.embed_url = _embed_url_for(settings)
        self.model = _DEFAULT_EMBED_MODEL
        self._available: bool | None = None

    def _embed_sync(self, inputs: list[str]) -> list[list[float]] | None:
        try:
            response = httpx.post(
                self.embed_url,
                json={"model": self.model, "input": inputs},
                timeout=_TIMEOUT_SECONDS,
            )
            response.raise_for_status()
            data = response.json()
            embeddings = data.get("embeddings") or []
            if len(embeddings) != len(inputs):
                return None
            return [list(map(float, e)) for e in embeddings]
        except Exception:
            return None

    @staticmethod
    def _chunk_texts(chunks: list[dict[str, Any]]) -> list[str]:
        return [
            " ".join(
                part
                for part in (
                    c.get("section") or "",
                    c.get("text") or "",
                    c.get("unicode_text") or "",
                )
                if part
            )
            for c in chunks
        ]

    def _pick(
        self,
        embeddings: list[list[float]],
        chunks: list[dict[str, Any]],
        budget: int,
        per_file_cap: int,
        min_similarity: float,
    ) -> list[dict[str, Any]]:
        query_vec = embeddings[0]
        scored: list[tuple[float, int, dict[str, Any]]] = []
        per_file: dict[str, int] = {}
        for index, chunk in enumerate(chunks):
            file_id = chunk.get("file_id") or ""
            if per_file.get(file_id, 0) >= per_file_cap:
                continue
            similarity = _cosine(query_vec, embeddings[index + 1])
            if similarity < min_similarity:
                continue
            scored.append((similarity, index, chunk))
            per_file[file_id] = per_file.get(file_id, 0) + 1
        scored.sort(key=lambda item: -item[0])
        selected: list[dict[str, Any]] = []
        for similarity, _, chunk in scored[:budget]:
            chunk.setdefault("_embed_similarity", round(similarity, 4))
            selected.append(chunk)
        return selected

    def sync_select(
        self,
        chunks: list[dict[str, Any]],
        query: str,
        *,
        budget: int,
        per_file_cap: int = 3,
        min_similarity: float = 0.35,
    ) -> list[dict[str, Any]]:
        """Embedding-based selection; mirrors Retriever.select's contract.

        Blocking: do not call this from the event loop thread when the
        endpoint may be slow — prefer ``async_select`` there.
        """
        if budget <= 0 or not chunks:
            return []
        if self._available is False:
            # Breaker latched off by an earlier failed round-trip: skip the
            # network entirely instead of paying the timeout on every turn.
            return []
        embeddings = self._embed_sync([query, *self._chunk_texts(chunks)])
        if embeddings is None:
            self._available = False
            return []
        self._available = True
        return self._pick(embeddings, chunks, budget, per_file_cap, min_similarity)

    async def async_select(
        self,
        chunks: list[dict[str, Any]],
        query: str,
        *,
        budget: int,
        per_file_cap: int = 3,
        min_similarity: float = 0.35,
    ) -> list[dict[str, Any]]:
        """Async twin of ``sync_select`` with identical results and semantics.

        The embedding HTTP round-trip runs on a worker thread, so the event
        loop stays responsive while a slow or hung endpoint pends.
        """
        if budget <= 0 or not chunks:
            return []
        if self._available is False:
            return []
        payload = [query, *self._chunk_texts(chunks)]
        embeddings = await asyncio.to_thread(self._embed_sync, payload)
        if embeddings is None:
            self._available = False
            return []
        self._available = True
        return self._pick(embeddings, chunks, budget, per_file_cap, min_similarity)


# Process-wide singletons, one per configured embed URL. Every select_hybrid
# call used to construct a fresh EmbedFallback, which reset the availability
# breaker each turn; sharing one instance lets the latch survive across turns.
_fallback_registry: dict[str, EmbedFallback] = {}
_registry_lock = threading.Lock()


def get_embed_fallback(settings: Settings) -> EmbedFallback:
    """Return the shared ``EmbedFallback`` for this settings' embed URL."""
    url = _embed_url_for(settings)
    with _registry_lock:
        fallback = _fallback_registry.get(url)
        if fallback is None:
            fallback = EmbedFallback(settings)
            _fallback_registry[url] = fallback
        return fallback


def reset_embed_fallbacks() -> None:
    """Drop cached singletons (test isolation)."""
    with _registry_lock:
        _fallback_registry.clear()