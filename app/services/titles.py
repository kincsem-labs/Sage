"""Shared session-title derivation.

Single home for the auto-title prompt, document-excerpt budget, and
sanitization chain so the POST /sessions/{id}/title endpoint and the
in-turn live title push cannot drift apart.
"""
from __future__ import annotations

import re

TITLE_SYSTEM_PROMPT = (
    "Create one concise session title, 3 to 7 words, based on the "
    "actual content of the uploaded documents, not the file name. "
    "Return only the title. "
    "Do not include secrets, credentials, personal data, or quotation marks."
)


def title_excerpt(chunks: list[dict], budget: int = 3000) -> str:
    # first chunk of each file, labelled and capped, so the title reflects the subject
    seen: set[str] = set()
    parts: list[str] = []
    used = 0
    for chunk in chunks:
        file_name = chunk.get("file_name") or ""
        if file_name in seen:
            continue
        seen.add(file_name)
        section = (chunk.get("section") or "").strip()
        text = (chunk.get("unicode_text") or chunk.get("text") or "").strip()
        if section:
            text = f"{section}: {text}" if text else section
        if not text:
            continue
        text = re.sub(r"\s+", " ", text)[:1500]
        parts.append(f"[{file_name}] {text}")
        used += len(text) + len(file_name)
        if used >= budget:
            break
    return "\n".join(parts)


def build_title_messages(goal: str, excerpt: str) -> list[dict]:
    user_content = f"Goal: {goal[:2000]}"
    if excerpt:
        user_content += f"\n\nDocument content:\n{excerpt}"
    return [
        {"role": "system", "content": TITLE_SYSTEM_PROMPT},
        {"role": "user", "content": user_content},
    ]


def sanitize_title(title: str) -> str:
    title = re.sub(
        r"(?i)(?:api[_ -]?key|secret|token|password|authorization)\s*[:=]\s*\S+",
        "",
        title,
    )
    title = re.sub(r"\b(?:sk|pk)-[A-Za-z0-9_-]{12,}\b", "", title)
    title = re.sub(r"[\r\n\t]+", " ", title)
    title = title.strip().strip("\"'`")
    title = re.sub(r"\s+", " ", title)
    return title