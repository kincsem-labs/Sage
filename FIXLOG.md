# FIXLOG — feat/live-stream-be (live streaming + live title push)

Base: main @ 91a42d8. Scope: app/ + tests/ + README SSE paragraph + this log.
No static/, no prod tree touched. Baseline suite expected 578 (main @ 91a42d8).

## Owner asks

1. "title doesnt change unless i refresh the page... title gets generated but it
   doesnt update on the top unless i manually refresh"
2. "i want the chat to be streamed live instead of in big chunks. i want to see
   the thinking streamed sentence per sentence. same thing with main chat."

## Investigation findings (pre-implementation)

- Prod .env carries SAGE_STREAMING=false (verified via /proc/<pid>/environ of
  the :8015 unit), so the live deployment runs the LEGACY buffered pipeline:
  OllamaClientConfig.streaming=False + thinking on (default) routes every turn
  through core.py `_hybrid_chat`, which (a) batches ALL thinking into ONE
  consolidated chunk and (b) batches ALL content + tool_calls into ONE final
  chunk; turn.py then gates delta forwarding on settings.streaming and emits a
  single buffered_text. That is exactly the owner's "big chunks" + non-live
  thinking symptom. The repo DEFAULT is streaming=true (that path already
  forwards per-provider-chunk deltas), but live delivery must not require an
  ops opt-in flip.
- Title: the ONLY writer is POST /api/sessions/{id}/title (app/api/sessions.py),
  which the frontend fires AFTER the turn's SSE closes (workspace ~L2286,
  first_turn). Nothing inside the turn pipeline ever changes or announces the
  title, so no live channel existed to carry it. Titles persist (correct after
  refresh) -- the gap is purely the missing in-turn push.
- brot proxy (:11435, ThreadingHTTPServer) flushes per chunk on its stream=True
  path (cloud-key AND refinery-seat paths), so provider-level increments reach
  sage undelayed; all batching was in sage.

## Frozen-wire plan (frontend fixer works in parallel)

- delta frames forwarded AS ITEMS ARRIVE regardless of settings.streaming;
  buffered_text demoted to pure fallback: emitted only when the model loop
  produced no live content delta (canned notices, tool-only fallback prose).
  meta/done/tool_call/tool_result/reset shapes untouched; error envelope
  byte-identical.
- thinking: _hybrid_chat relays each thinking delta live (consolidated tail
  removed); turn.py already forwards per item -- nothing batches.
- NEW additive SSE event {"type":"title","title":str}: the turn derives the
  auto-title itself on the first prose turn of a FILE-BACKED session whose
  title is still the creation default (goal prefix), persists via the existing
  update_title, and yields the event once, immediately before done. Derivation
  shares one helper with the /title endpoint (same prompt, excerpt budget,
  sanitization chain). Guarded: try/except + time bound, never fails a turn.

## Implementation (complete)

- `app/services/titles.py` (NEW): single home for TITLE_SYSTEM_PROMPT,
  title_excerpt (per-file first chunk, 3000-char budget), build_title_messages,
  sanitize_title (secret patterns -> collapse -> quote strip). Endpoint and
  in-turn push import the same symbols; parity pinned.
- `app/llm/client/core.py`: `_hybrid_chat` rewritten from "buffer thinking into
  one consolidated chunk + buffer content/tool_calls into one final chunk" to
  RELAY thinking and content deltas LIVE per provider increment; tool_calls
  still accumulate and ride the terminal chunk complete. Watchdog/close
  discipline unchanged (shield/cancel/finally, cancel pending read on timeout,
  aclose stream on every exit). Terminal chunk now carries only tool_calls +
  done signal. Leak-strip stays where it has always lived for this config:
  `stream_chat` wrapper strips per delta; persistence path strips joined text.
- `app/services/sessions/turn.py`: delta forwarding UNGATED by
  settings.streaming (frames ride the wire as items arrive); new
  `sent_live_delta` flag so buffered_text is emitted ONLY when zero live
  deltas shipped this turn (fallback channel: canned notices, tool-only
  fallback prose); strict-mode backstop delta marks itself shipped. In-turn
  title push after persist, before done: fires when the model loop produced
  prose on a FILE-BACKED session whose title still equals the creation default
  (goal prefix), derives via shared titles helpers under a 20s bound, persists
  via existing update_title, yields one additive {"type":"title","title":...}.
  Any failure swallowed; title never breaks or delays done.
- `app/api/sessions.py`: local _title_excerpt/prompt/sanitize removed; imports
  all three from app.services.titles. Endpoint behavior unchanged.
- `tests/test_live_stream_title.py` (NEW, 10 pins): hybrid live relay of both
  channels; terminal-chunk tool integrity; incremental deltas under
  streaming=False; unbatched thinking frames; buffered_text fallback-only;
  title event (full ASGI+SSE round trip, persisted, once-ever across turns);
  NO title for fileless sessions (exact-sequence surfaces clean); title
  derivation explosion skips silently (done survives); ENDPOINT/TURN parity;
  TOOL-RUNNING first turn still pushes title (live-discovered regression pin).
- README SSE paragraph + sequence diagram updated (title opt block,
  incremental-delta semantics, fallback-only buffered_text).

## Live bug found & fixed during proofing

First live proof attempt exposed a STARVATION BUG invisible to unit pins:
the original guard skipped title derivation whenever ANY tool ran
(`model_produced and not ran_tool`). But prod teaching turns almost ALWAYS
call run_probe on their first turn (observed live: both probes called tools),
so the feature would have starved everywhere real traffic landed. Derivation
input is (goal, file excerpt) -- independent of tool calls -- so the gate is
now `model_produced and session.file_ids`; the still-default-title check keeps
it self-limiting to once ever. Pinned by
test_title_push_survives_a_tool_running_first_turn. Lesson recorded: fake
LLMs that never call tools cannot catch tool-gating bugs; prove on a backend
whose tool use is realistic.

## Verification

- Full suite: 588 passed (578 baseline @ main 91a42d8 + 10 new pins),
  frozen characterization pins untouched and green.
- LIVE PROOF A (isolated :8409, REAL brot9 via prod .env creds, prod-parity
  SAGE_STREAMING=false, thinking on): plain turn delivered 31+34 delta frames
  and 80-88 thinking frames over real sockets with genuine timing spread
  (max inter-frame gap 14.89s spanning a tool round-trip), buffered_text=0.
  Pre-fix this exact configuration emitted ONE buffered_text and one
  consolidated thinking chunk. Killed after.
- LIVE PROOF B (isolated :8410 against a local Ollama-protocol mock, paced
  0.12s/frame, prod parity streaming=false + thinking on): real HTTP/SSE
  socket showed frame order meta -> thinking x10 -> delta x14 -> title ->
  done; delta span 1.57s at ~0.12s spacing; exactly one
  {"type":"title","title":"Fractions Are Equal Parts"} before done, persisted,
  no re-emission on the second turn; buffered_text=0. Killed after.
- brot9 flakiness note (NOT a code defect): one real-model Proof B attempt died
  because the model called generate_figure (~175s hang -> upstream empty ->
  retryable error ended the turn before finalize). The turn correctly ended on
  the untouched error envelope; the deterministic mock backend proves the
  title path independently.

- [x] baseline suite green confirmation (578 @ 91a42d8)
- [x] core.py: hybrid thinking relayed live
- [x] turn.py: ungated delta forwarding + fallback-only buffered_text
- [x] titles: shared derivation helper + in-turn push + endpoint parity
- [x] regression tests (new file, 10 pins incl. live-discovered regression)
- [x] full suite green (588)
- [x] live proof (:8409 real model + :8410 deterministic mock), killed after
- [x] README SSE paragraph updated
- [x] terse commits + push of feat/live-stream-be

---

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
