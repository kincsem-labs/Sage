## Backend QA wave (PR #87)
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
## Frontend QA wave (PR #88)
# FIXLOG — QA backend pass 2 (fix/qa-backend2) — COMPLETE

Status: all three specs implemented + regression-pinned. Full suite 578 passed
(563 baseline + 15 new pins in tests/test_qa_pass2_fixes.py). Pins verified to
bite: each inverted individually against the unfixed code (stash-inversion runs
for L1/L2 fail exactly the target tests). Diff scope: app/ + tests/ + this log;
no static/, no prod tree touched, no api_key literal anywhere in the diff.

Base: main @ 2492a3f; app/ + tests/ byte-identical to the live-QA repro point 08a8e88 (verified: `git diff --stat 08a8e88..HEAD -- app/ tests/` empty). Baseline suite: 563 passed.

## L1 (High) Strict-mode off-topic bait -> completely EMPTY assistant reply, no error event — FIXED

**Root cause (where zero-content escapes terminal content):** turn.py's post-loop finalize emits `done(message_id=None)` with NO delta/buffered_text whenever `full_text` is empty. Several upstream paths funnel to an empty buffer WITHOUT raising:
- thinking-only completion (client treats thinking as content -> no silent-empty retry; turn.py buffers thinking separately, never into `buffer`);
- completion whose every content chunk is pure leaked-call text (leak guard strips to "" in `stream_chat` wrapper -> zero deltas, client saw content so no retry);
- tool-only dead end whose `_fallback_prose_message` also returns "".
The pure silent-empty case (zero chunks) already ends in a ProviderError error event via core.py's terminal chunk; the hole is the *empty-buffer* cases above. In a strict session WITH files, `strict_mode` flag is False (chunks exist), so the sufficiency-notice short-circuit never fires and the bait reaches the model.

**Fix:** after the fallback-prose block, when `mode == "strict"` and `full_text` is still empty, finalize with a canned refusal (`STRICT_EMPTY_REPLY`) using the EXISTING wire conventions: streaming mode -> one `delta` event; buffered mode -> the existing single `buffered_text` emission; message persisted via `persist_message` (marker row becomes partial=0, so no ghost row); `done` carries the real message_id — same shape the strict sufficiency notice already ships. Grounded mode and every non-empty reply are untouched (grounded zero-content pin `test_zero_content_completion_leaves_no_empty_assistant_row` stays green: done(message_id=None), no error). Normal-flow bytes unchanged: branch fires only on strict + empty.

## L2 (Medium) Ghost-row cleanup lazy on client disconnect — FIXED (eager close + load-time sweep)

**Root cause:** on disconnect, starlette/uvicorn can abandon the response-body iterator without resuming or closing it. The heartbeat wrapper in app/sse.py holds the last item and only recreates the anext task upon RESUME; if the consumer drops the wrapper while it is suspended at its own `yield` (holding an item, anext task already completed), neither the heartbeat nor the inner turn generator is ever resumed/closed -> the turn generator's finally (persist_partial_content + discard_empty_partial + end_inflight) waits on async-gen GC finalization = unknown delay, during which the partial=1 row is queryable (and whitespace-only partials render as blank bubbles because load_full's visibility filter is `content != ''`, not TRIM-based).

**Fix (three layers):**
1. app/sse.py heartbeat finally: explicitly `await iterator.aclose()` the inner generator after the existing cancel/await-next dance. Covers both abandon shapes (parked-at-yield and pending-anext); aclose on an exhausted/closed generator is a no-op/tolerated. Wire bytes on the happy path unchanged (finally-only change).
2. app/services/sessions/session.py `load_full`: sweep orphaned `role='assistant' AND partial=1 AND TRIM(content)=''` rows for the session at message-load time, guarded by a 900s created_at cutoff (> turn wall-clock budget 300s + slack) so a LIVE turn's marker can never be swept. Idempotent DELETE; also drains pre-existing ghosts from prod DBs on first reload after deploy. Hidden-continue intercept residue (pinned) ages out only after the cutoff — immediate post-turn assertions unaffected.
3. load_full visibility filter tightened `content != ''` -> `TRIM(content) != ''` so whitespace-only partial rows never render as blank bubbles even inside the grace window.

Not touched (observed, out of scope): `SageOllamaClient.begin_inflight` records `owner=current_task()` inside the first anext task, but each heartbeat anext is a fresh task, so `end_inflight`'s owner check can mismatch and the inflight entry is never popped (FakeLLM pops unconditionally, so the suite never sees it). Row cleanup is unaffected; flagged for a separate pass.

## L3 (Investigate + fix-if-cheap) Two production-env issues

### (a) ollama /api/embed 404 -> silent RAG degradation — FIXED (visible in health)

Diagnosis: `EmbedFallback._embed_sync` swallows every failure (404 included), latches `_available=False`, and semantic retrieval dies silently; lexical-only still answers, so nothing surfaces. Model claiming "your PDF didn't come through" is confabulation on top of working-if-degraded retrieval — the actionable defect is invisibility.

Fix: `EmbedFallback.probe()/probe_sync()` — cheap 5s-timeout POST to /api/embed with a 60s result cache on the shared singleton, never raises, never touches the behavioral `_available` latch. `embed_availability_warning(settings)` turns a failed probe into one operator-facing sentence. `/api/health` gains an ADDITIVE `warnings: []` field (HealthReport) carrying it; `status` semantics untouched (keyword-only retrieval still serves — pins stay green, no false "degraded"). Health is unauthenticated, so the detail string carries only exception type / HTTP status, never hosts or credentials.

### (b) generate_figure turn hung >4 min — DIAGNOSED + BOUNDED (cheap fix applied)

**Where the hang sits:** `generate_figure` -> `actions._run_generate` -> nested `llm.complete_json` -> non-streaming `_single_chat`, bounded per-attempt by `request_timeout=120s` x `max_retries=3` + backoff ~= 6 min worst case. Crucially this runs inside turn.py's `await execute_tool(...)` — OUTSIDE `_iter_stream_items` scope (that watchdog only guards READS FROM THE OUTER PROVIDER STREAM; while a tool executes, no read is pending and no idle timer runs) and outside the F7 wall-clock budget check (evaluated only BETWEEN tool-loop iterations). Result: a wedged nested completion burns >4 min with zero server-side bound; only the frontend pill is honest. Confirmed by reading wrap scope, not guessed.

**Fix:** `_execute_tool_within_budget(name, args, ctx, turn_started_at)` in turn.py wraps every in-loop `execute_tool` call (and the deterministic post-loop `run_probe` injection) in `asyncio.wait_for` bounded by the REMAINING turn budget (floor 1.0s). Timeout rides the EXISTING tool-result error shape (`{"error": "timeout"}` -> `tool_result` summary "error: timeout" -> model sees it and adapts; history stays balanced because the tool message is still appended). No new wire shape; normal-flow tools (well under budget) pass through identically. Residual, documented: post-loop `_fallback_prose_message` / progression `complete_json` calls keep the client's own per-attempt bound (120s x attempts) and are not budget-wrapped — bounded overall by nothing beyond the client; left as-is to keep this pass minimal (flagged, not ignored).

## Verification
- Full pytest must pass (baseline 563 incl. tests/test_qa_backend_fixes.py); characterization pins frozen; error-envelope shapes byte-identical except where specs demand NEW behavior (none: L1 uses existing delta/buffered_text/done conventions, L3b uses the existing tool_result error shape, L3a is an additive health field).
- New regression pins: tests/test_qa_pass2_fixes.py (L1 strict empty -> canned reply persisted + no ghost; grounded unchanged; L2 heartbeat eager close, turn-abandon cleanup, load sweep grace/scoping, whitespace visibility; L3a health warning + probe mapping/cache; L3b tool budget timeout result).
