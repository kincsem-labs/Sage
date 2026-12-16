from __future__ import annotations

import hashlib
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


_TOKEN_CACHE_MAX_ENTRIES = 4096
_RANK_CACHE_MAX_ENTRIES = 32

# Cached values are read-only after insertion: callers must not mutate the
# token lists handed back by _chunk_tokens.
_token_cache: "OrderedDict[Any, tuple[list[str], str, str, str]]" = OrderedDict()
_rank_cache: "OrderedDict[tuple[Any, ...], tuple[int, ...]]" = OrderedDict()
_cache_lock = threading.Lock()
_cache_stats = {"token_hits": 0, "token_misses": 0, "rank_hits": 0, "rank_misses": 0}


def _chunk_text_fields(chunk: dict[str, Any]) -> tuple[str, str, str]:
    return (
        chunk.get("text") or "",
        chunk.get("unicode_text") or "",
        chunk.get("section") or "",
    )


def _chunk_cache_key(chunk: dict[str, Any]) -> tuple:
    """Fast lookup identity for one chunk row.

    Chunk rows are immutable in the app's data model: re-ingest deletes them
    and inserts fresh rows with new ids, and no code path updates chunk text
    in place. Ids therefore pin content for a row's lifetime; the stored
    entry additionally carries the source fields and re-verifies equality on
    every hit, so even hand-built corpora that recycle an id with edited text
    cannot serve stale tokens. Id-less dicts fall back to a content digest.
    """
    text, unicode_text, section = _chunk_text_fields(chunk)
    chunk_id = chunk.get("id")
    if chunk_id is not None:
        return ("id", chunk_id, len(text), len(unicode_text), len(section))
    digest = hashlib.blake2b(
        f"{text}\x00{unicode_text}\x00{section}".encode("utf-8"), digest_size=16
    ).digest()
    return ("hash", digest)


def _chunk_tokens(chunk: dict[str, Any]) -> list[str]:
    key = _chunk_cache_key(chunk)
    text, unicode_text, section = _chunk_text_fields(chunk)
    with _cache_lock:
        cached = _token_cache.get(key)
        if cached is not None:
            tokens, cached_text, cached_unicode, cached_section = cached
            if (
                cached_text == text
                and cached_unicode == unicode_text
                and cached_section == section
            ):
                _token_cache.move_to_end(key)
                _cache_stats["token_hits"] += 1
                return tokens
            del _token_cache[key]
        _cache_stats["token_misses"] += 1
    tokens = tokenize(text, unicode_text)
    tokens.extend(tokenize(section))
    with _cache_lock:
        _token_cache[key] = (tokens, text, unicode_text, section)
        _token_cache.move_to_end(key)
        while len(_token_cache) > _TOKEN_CACHE_MAX_ENTRIES:
            _token_cache.popitem(last=False)
    return tokens


def _content_signature(chunk: dict[str, Any]) -> tuple:
    """Per-chunk identity for the corpus fingerprint.

    Built-in str hashes are stable within a process (the lifetime of these
    caches), so hashing text/unicode/section makes the fingerprint track any
    content change; accidental 64-bit collisions across a corpus are
    negligible, and a collision would require two chunks with equal ids,
    lengths, and hashes simultaneously.
    """
    text, unicode_text, section = _chunk_text_fields(chunk)
    chunk_id = chunk.get("id")
    identity = chunk_id if chunk_id is not None else hashlib.blake2b(
        text.encode("utf-8"), digest_size=8
    ).hexdigest()
    return (
        identity,
        len(text),
        hash(text),
        len(unicode_text),
        hash(unicode_text),
        len(section),
        hash(section),
    )


def _corpus_fingerprint(chunks: list[dict[str, Any]]) -> tuple:
    return (len(chunks), *(_content_signature(chunk) for chunk in chunks))


def _compute_rank_order(chunks: list[dict[str, Any]], query: str) -> tuple[int, ...]:
    query_tokens = tokenize(query)
    tokens_per_chunk = [_chunk_tokens(chunk) for chunk in chunks]
    total = len(chunks)

    document_frequency: dict[str, int] = {}
    for tokens in tokens_per_chunk:
        for token in set(tokens):
            document_frequency[token] = document_frequency.get(token, 0) + 1

    def idf(token: str) -> float:
        df = document_frequency.get(token, 0)
        return math.log((1 + total) / (1 + df)) + 1.0

    scored: list[tuple[float, int]] = []
    if query_tokens:
        max_index = max(1, total - 1)
        for index, tokens in enumerate(tokens_per_chunk):
            counts: dict[str, int] = {}
            for token in tokens:
                counts[token] = counts.get(token, 0) + 1
            score = sum(counts.get(token, 0) * idf(token) for token in query_tokens)
            if score > 0:
                score += 0.01 * (1.0 - index / max_index)
                scored.append((score, index))
    else:
        scored = [(0.0, index) for index in range(total)]
    scored.sort(key=lambda item: (-item[0], item[1]))
    return tuple(index for _score, index in scored)


def _ranked_indices(chunks: list[dict[str, Any]], query: str) -> tuple[int, ...]:
    """Chunk indices in best-first order, cached per (corpus content, query)."""
    key = (*_corpus_fingerprint(chunks), query)
    with _cache_lock:
        cached = _rank_cache.get(key)
        if cached is not None:
            _rank_cache.move_to_end(key)
            _cache_stats["rank_hits"] += 1
            return cached
        _cache_stats["rank_misses"] += 1
    order = _compute_rank_order(chunks, query)
    with _cache_lock:
        _rank_cache[key] = order
        _rank_cache.move_to_end(key)
        while len(_rank_cache) > _RANK_CACHE_MAX_ENTRIES:
            _rank_cache.popitem(last=False)
    return order


class Retriever:
    def select(
        self,
        chunks: list[dict[str, Any]],
        query: str,
        *,
        budget: int,
        per_file_cap: int = 3,
    ) -> list[dict[str, Any]]:
        """Rank chunks against the query and return the top-budget slice.

        Ranking is memoised process-wide: per-chunk tokens are cached by
        chunk identity (verified against the source text on every hit), and
        the full rank order is cached per corpus fingerprint plus query.
        Repeat selections over an unchanged corpus therefore skip regex and
        math tokenization entirely. Only the rank ORDER is cached; budget and
        per-file caps are applied per call exactly as before, and the
        returned entries are the caller's own chunk dicts.
        """
        if budget <= 0 or not chunks:
            return []
        per_file_cap = max(1, per_file_cap)

        selected: list[dict[str, Any]] = []
        per_file: dict[str, int] = {}
        for index in _ranked_indices(chunks, query):
            chunk = chunks[index]
            file_id = chunk.get("file_id") or ""
            if per_file.get(file_id, 0) >= per_file_cap:
                continue
            if len(selected) >= budget:
                break
            per_file[file_id] = per_file.get(file_id, 0) + 1
            selected.append(chunk)
        return selected


def reset_retrieval_caches() -> None:
    """Drop cached tokens, rank orders, and stats (test isolation)."""
    with _cache_lock:
        _token_cache.clear()
        _rank_cache.clear()
        for name in _cache_stats:
            _cache_stats[name] = 0


def retrieval_cache_stats() -> dict[str, int]:
    """Hit/miss counters for the token and rank caches."""
    with _cache_lock:
        return dict(_cache_stats)