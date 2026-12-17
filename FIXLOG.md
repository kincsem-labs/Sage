# FIXLOG — fix/qa-fe2

Frontend UX pass on `static/sage-workspace.html` (+ `static/sage.css` if needed). No app/ changes, nothing persisted; pure view layer over the existing stream.

## In progress / done

- [x] Baseline: pytest full suite green (563 passed), branch cut from main @ 2492a3f.
- [ ] THINKING SUBTEXT STRIP: render the previously-discarded `{type:'thinking'}` SSE events as a compact collapsible monospace strip inside the assistant message area.
  - Hidden by default while reasoning flows normally (fast answers visually unchanged).
  - Auto-expands when thinking goes silent > ~20s OR accumulated thinking exceeds ~400 chars; collapses again when the answer starts streaming or the turn ends.
  - Sanitized: tool-call/JSON-looking fragments dropped, control chars stripped, visible tail capped at ~600 chars; `textContent` only — never innerHTML for untrusted model output (XSS gate).
  - `aria-live="polite"` on the body; expand transition suppressed under `prefers-reduced-motion`.
  - Timer hygiene: cleared on stop/error/reset/stream end; wire handling and event order untouched.
- [ ] Quiz wrong-answer polish: after a grade reveals an explanation, scroll the *explanation* into view smoothly (extend the existing applyLiveGrade scrollIntoView; honor prefers-reduced-motion; dedupe vs recent B5 wiring).
- [ ] Verification: node --check on every inline script block; pytest full suite; browser eyeball on isolated instance :8406.

## Notes

- Thinking deltas arrive as `{type:'thinking', thinking:'...'}` (app/services/sessions/turn.py forwards them verbatim; frontend previously discarded with `void ev`).
- SSE keep-alives are comment lines (`: ping`), not `data:` events, so a thinking-silence timer is unaffected by heartbeats.