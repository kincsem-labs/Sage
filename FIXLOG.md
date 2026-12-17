# FIXLOG — fix/qa-fe2

Frontend UX pass on `static/sage-workspace.html` only. No app/ changes, nothing persisted; pure view layer over the existing stream.

## Done

- [x] Baseline: pytest full suite green (563 passed), branch cut from main @ 2492a3f.
- [x] THINKING SUBTEXT STRIP: previously-discarded `{type:'thinking'}` SSE events now feed a compact collapsible monospace strip inside the assistant message area (first child of the typing-indicator bubble, then reparented above the streaming bubble).
  - Collapsed by default → fast answers visually unchanged.
  - Auto-expands when thinking goes silent > 20s OR accumulated thinking exceeds 400 chars (gold tint via `.auto`, echoing the stalled-state palette); collapses again when the answer starts streaming (`think_answer_started()` on both delta and buffered_text paths) and on turn end/reset/error (`think_turn_end()` at turn start + end).
  - Sanitized: tool markup / JSON-ish fragments / base64 blobs replaced with `…`, control chars stripped, visible tail capped at 600 chars (`THINK_TAIL_CHARS`), raw buffer memory-capped at 4000. Rendering is `textContent` ONLY — never innerHTML for untrusted model output (XSS gate verified in browser: injected `<img onerror>` stays literal text, zero element children).
  - `aria-live="polite"` body; toggle button with `aria-expanded`; manual toggle wins for the rest of the turn. No transitions/animations anywhere in the strip → prefers-reduced-motion respected by construction.
  - Timer hygiene: single 2s interval, cleared on stop/error/reset/stream end; wire handling and event order untouched; nothing written to DB.
- [x] Quiz wrong-answer polish: `applyLiveGrade` now scrolls the revealed *explanation* (not just the card top) into view smoothly, wrapped in `requestAnimationFrame` so layout settles first; behavior switches to `auto` under reduced motion. Deduped: extends the pre-existing single card-level scrollIntoView rather than adding a second call.
- [x] Verification: node --check OK on both inline script blocks; pytest 563 passed post-change; browser-tested via static server — strip lifecycle (default collapse → auto-expand on length/silence → remount above bubble → re-collapse on answer → cleanup) all asserted true, plus visual eyeball (gold "▸ thinking" label + muted mono reasoning block, consistent with design language).

## Notes

- Thinking deltas arrive as `{type:'thinking', thinking:'...'}` (app/services/sessions/turn.py forwards them verbatim; frontend previously discarded with `void ev`).
- SSE keep-alives are comment lines (`: ping`), not `data:` events, so a thinking-silence timer is unaffected by heartbeats.
- `reduced_motion` stub already exists on this page (animations force-enabled); reused for the quiz-scroll guard.