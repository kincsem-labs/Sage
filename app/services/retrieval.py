from __future__ import annotations

import math
import re
import threading
from collections import OrderedDict
from typing import Any

from app.services.math_tokens import tokenize_math

STOPWORDS = {
    "a",
    "an",
    "the",
    "and",
    "or",
    "but",
    "of",
    "to",
    "in",
    "on",
    "for",
    "with",
    "is",
    "are",
    "was",
    "were",
    "be",
    "been",
    "being",
    "this",
    "that",
    "these",
    "those",
    "it",
    "its",
    "what",
    "which",
    "who",
    "how",
    "why",
    "when",
    "as",
    "at",
    "by",
    "from",
    "than",
    "then",
    "so",
    "if",
    "about",
    "not",
    "do",
    "does",
    "did",
    "can",
    "could",
    "will",
    "would",
    "should",
    "have",
    "has",
    "had",
    "there",
    "their",
    "your",
    "you",
    "please",
    "me",
}
_TOKEN_RE = re.compile(r"[a-z0-9']+")


def tokenize(text: str, math_text: str = "") -> list[str]:
    tokens = [
        token for token in _TOKEN_RE.findall(text.lower()) if token not in STOPWORDS
    ]
    tokens.extend(tokenize_math(text))
    tokens.extend(tokenize_math(math_text))
    return tokens


# ---------------------------------------------------------------------------
# PERF-01: process-wide retrieval caches.
#
# Every chat turn reloaded the whole selected corpus and re-tokenized every
# chunk from scratch. Two bounded caches remove that repeated work:
#
# - ``ChunkTokenCache``  memoizes each chunk's token vector, keyed by
#   ``(chunk.id, file.updated_at)``. Including the file's ``updated_at``
#   makes the identity exact: a re-ingest bumps ``updated_at``, so the key
#   changes and a stale entry can never be served. Only chunks carrying BOTH
#   an id and a ``file_updated_at`` are cached — hand-built dicts (unit tests,
#   ad-hoc callers) fall through to the uncached path, unchanged.
# - ``_SelectionMemo``   memoizes the final selected-chunk list per
#   ``(corpus fingerprint, query)``, so a repeated query over an unchanged
#   library skips ranking entirely. The fingerprint is the set of
#   ``(file_id, updated_at)`` pairs of the ready corpus, so any library change
#   invalidates it.
#
# Both are LRU-bounded and lock-guarded: one process serves many SSE streams
# and asyncio worker threads at once. Cached values are treated as immutable;
# callers must copy before mutating anything they received from a cache.
# ---------------------------------------------------------------------------


class ChunkTokenCache:
    """Bounded LRU of per-chunk token vectors."""

    def __init__(self, maxsize: int = 8192) -> None:
        self._store: OrderedDict[Any, list[str]] = OrderedDict()
        self._maxsize = max(1, maxsize)
        self._lock = threading.Lock()
        self.hits = 0
        self.misses = 0

    def get(self, key: Any) -> list[str] | None:
        with self._lock:
            value = self._store.get(key)
            if value is not None:
                self._store.move_to_end(key)
                self.hits += 1
                return value
        self.misses += 1
        return None

    def put(self, key: Any, value: list[str]) -> None:
        with self._lock:
            self._store[key] = value
            self._store.move_to_end(key)
            while len(self._store) > self._maxsize:
                self._store.popitem(last=False)

    def __len__(self) -> int:
        with self._lock:
            return len(self._store)

    def reset(self) -> None:
        with self._lock:
            self._store.clear()
            self.hits = 0
            self.misses = 0


class _SelectionMemo:
    """Bounded LRU of selected-chunk lists keyed by (corpus fingerprint, query)."""

    def __init__(self, maxsize: int = 256) -> None:
        self._store: OrderedDict[Any, list[dict]] = OrderedDict()
        self._maxsize = max(1, maxsize)
        self._lock = threading.Lock()
        self.hits = 0
        self.misses = 0

    def get(self, key: Any) -> list[dict] | None:
        with self._lock:
            value = self._store.get(key)
            if value is not None:
                self._store.move_to_end(key)
                self.hits += 1
                return value
        self.misses += 1
        return None

    def put(self, key: Any, value: list[dict]) -> None:
        with self._lock:
            self._store[key] = value
            self._store.move_to_end(key)
            while len(self._store) > self._maxsize:
                self._store.popitem(last=False)

    def __len__(self) -> int:
        with self._lock:
            return len(self._store)

    def reset(self) -> None:
        with self._lock:
            self._store.clear()
            self.hits = 0
            self.misses = 0


_token_cache = ChunkTokenCache()
_selection_memo = _SelectionMemo()

# Candidate bound fed to ranking. Corpora at or below ``max_total`` pass
# through untouched — zero behavioural change for normal sessions — so only a
# pathological library is thinned, deterministically, before ranking. Without
# the bound, one huge upload made every single turn rank tens of thousands of
# chunks (re-tokenization included on cache-cold corpora).
RETRIEVAL_MAX_CANDIDATES = 2000
RETRIEVAL_CANDIDATES_PER_FILE = 150


def reset_retrieval_caches() -> None:
    """Drop cached tokens and memoized selections (test isolation)."""
    _token_cache.reset()
    _selection_memo.reset()


def get_selection_memo() -> _SelectionMemo:
    """The process-wide selection memo (shared by sync and async selectors)."""
    return _selection_memo


def get_token_cache() -> ChunkTokenCache:
    """The process-wide chunk-token cache."""
    return _token_cache


def _chunk_identity(chunk: dict[str, Any]) -> tuple[Any, Any] | None:
    """Cache identity for a chunk, or None when it cannot be safely cached.

    Requires both a chunk id and the owning file's ``updated_at``; the version
    component is what makes a re-ingest invalidate the entry. Chunks lacking
    either (hand-built test dicts) return None and bypass the cache entirely.
    """
    chunk_id = chunk.get("id")
    version = chunk.get("file_updated_at")
    if chunk_id is None or version is None:
        return None
    return (chunk_id, version)


def _compute_chunk_tokens(chunk: dict[str, Any]) -> list[str]:
    # Section headings live only in location metadata (markdown headers, docx
    # heading styles, slide titles) and are the names users naturally query
    # by; index them into scoring alongside the body text.
    return (
        tokenize(chunk.get("text") or "", chunk.get("unicode_text") or "")
        + tokenize(chunk.get("section") or "")
    )


def _chunk_tokens(chunk: dict[str, Any]) -> list[str]:
    identity = _chunk_identity(chunk)
    if identity is None:
        return _compute_chunk_tokens(chunk)
    cached = _token_cache.get(identity)
    if cached is not None:
        return cached
    tokens = _compute_chunk_tokens(chunk)
    _token_cache.put(identity, tokens)
    return tokens


def _stride(items: list, k: int) -> list:
    """Evenly-spaced, order-preserving subsample of ``items`` down to ``k``."""
    n = len(items)
    if k >= n:
        return list(items)
    return [items[(i * n) // k] for i in range(k)]


def bound_retrieval_candidates(
    chunks: list[dict[str, Any]],
    *,
    max_total: int = RETRIEVAL_MAX_CANDIDATES,
    per_file_max: int = RETRIEVAL_CANDIDATES_PER_FILE,
) -> list[dict[str, Any]]:
    """Deterministically thin a candidate corpus before ranking.

    At or below ``max_total`` the list is returned unchanged. Above it, each
    file contributes at most ``per_file_max`` chunks (evenly spaced across the
    file so early chunks are not over-weighted), then the flattened set is
    spread down to ``max_total``. Same input always yields same output and
    order — selection stays reproducible under the cap.
    """
    if len(chunks) <= max_total:
        return chunks
    by_file: dict[Any, list[dict[str, Any]]] = {}
    order: list[Any] = []
    for chunk in chunks:
        file_id = chunk.get("file_id")
        if file_id not in by_file:
            by_file[file_id] = []
            order.append(file_id)
        by_file[file_id].append(chunk)
    thinned: list[dict[str, Any]] = []
    for file_id in order:
        thinned.extend(_stride(by_file[file_id], per_file_max))
    return _stride(thinned, max_total)


class Retriever:
    def select(
        self,
        chunks: list[dict[str, Any]],
        query: str,
        *,
        budget: int,
        per_file_cap: int = 3,
    ) -> list[dict[str, Any]]:
        if budget <= 0 or not chunks:
            return []
        per_file_cap = max(1, per_file_cap)

        query_tokens = tokenize(query)
        # PERF-01: per-chunk token vectors come from the shared LRU cache
        # (keyed by chunk id + file updated_at), so a repeated turn over an
        # unchanged library skips re-tokenization. Identity-bearing chunks hit
        # the cache; hand-built dicts fall through to a direct compute.
        tokens_per_chunk = [_chunk_tokens(chunk) for chunk in chunks]

        total = len(chunks)
        document_frequency: dict[str, int] = {}
        for tokens in tokens_per_chunk:
            for token in set(tokens):
                document_frequency[token] = document_frequency.get(token, 0) + 1

        def idf(token: str) -> float:
            df = document_frequency.get(token, 0)
            return math.log((1 + total) / (1 + df)) + 1.0

        if query_tokens:
            term_frequency: list[dict[str, int]] = []
            for tokens in tokens_per_chunk:
                counts: dict[str, int] = {}
                for token in tokens:
                    counts[token] = counts.get(token, 0) + 1
                term_frequency.append(counts)

            scored: list[tuple[float, int, dict]] = []
            max_index = max(1, total - 1)
            for index, chunk in enumerate(chunks):
                counts = term_frequency[index]
                score = sum(counts.get(token, 0) * idf(token) for token in query_tokens)
                if score > 0:
                    score += 0.01 * (1.0 - index / max_index)
                    scored.append((score, index, chunk))
        else:
            scored = [(0.0, index, chunk) for index, chunk in enumerate(chunks)]

        scored.sort(key=lambda item: (-item[0], item[1]))
        selected: list[dict[str, Any]] = []
        per_file: dict[str, int] = {}
        for score, index, chunk in scored:
            file_id = chunk.get("file_id") or ""
            if per_file.get(file_id, 0) >= per_file_cap:
                continue
            if len(selected) >= budget:
                break
            per_file[file_id] = per_file.get(file_id, 0) + 1
            selected.append(chunk)
        return selected
