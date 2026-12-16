/* sage spa workspace turn engine: the SSE streaming loop. faithful port of
   sendMessage() from the old sage-workspace.html, parameterized on the ws
   context. owns: hidden-continue turns, client_msg_id dedupe, delta/reset/meta/
   citation/buffered_text/done/error handling, the 45s inactivity watchdog, and
   post-turn card flush ordering (review -> figures -> probe/check). */

import { API, ARTIFACT_KIND } from './core.js';
import {
  applyLiveGrade, startProbeBatch, startReviewFromCards,
  buildFigureCard, dedupeQuestionText,
} from './cards.js';

function client_msg_id() {
  const web_crypto = globalThis.crypto;
  const uuid = globalThis.crypto?.randomUUID?.();
  if (uuid) return uuid;
  const bytes = new Uint8Array(16);
  if (web_crypto?.getRandomValues) {
    try { web_crypto.getRandomValues(bytes); } catch (_) { /* noop */ }
  }
  const now = Date.now();
  for (let i = 0; i < bytes.length; i += 1) {
    bytes[i] = ((Math.random() * 256) | 0) ^ ((now >>> ((i % 4) * 8)) & 255);
  }
  bytes[6] = (bytes[6] & 15) | 64;
  bytes[8] = (bytes[8] & 63) | 128;
  return [...bytes]
    .map((byte, index) => `${byte.toString(16).padStart(2, '0')}${[3, 5, 7, 9].includes(index) ? '-' : ''}`)
    .join('').slice(0, 36);
}

export async function sendMessage(ws) {
  const core = ws.core;
  const text = ws.input.value.trim();
  if (!text || ws.streaming) return;
  ws.input.value = '';
  ws.input.style.height = 'auto';

  // Fresh visit without a session: create one on the fly, then continue in place.
  if (!ws.sessionId) {
    try {
      const sr = await fetch(`${API}/sessions`, {
        method: 'POST',
        headers: { 'Content-Type': 'application/json' },
        body: JSON.stringify({ goal: text, grounding_mode: 'grounded' }),
      });
      if (!sr.ok) throw new Error('session create failed');
      const sd = await sr.json();
      ws.sessionId = sd.id || (sd.session && sd.session.id);
      if (!ws.sessionId) throw new Error('no session id returned');
      history.replaceState(null, '', `#/workspace?session=${encodeURIComponent(ws.sessionId)}`);
      if (ws.sessionTitle) ws.sessionTitle.textContent = ` - ${sd.title || text.slice(0, 40)}`;
      ws.refreshSessionsList();
    } catch (e) {
      core.setComposerError(ws, 'Could not create a session. Please try again.');
      setTimeout(() => core.clearComposerError(ws), 3000);
      ws.input.value = text;
      return;
    }
  }

  const first_turn = !ws.box.querySelector('.msg');
  // hidden continue: no visible user bubble for the server-orchestrated
  // advance; the button click is a UI action, not a learner message
  const hidden_continue = text === '[continue-lesson]';
  if (!hidden_continue) core.addMessage(ws, 'user', text);
  core.addTypingIndicator(ws);

  let fullText = '';
  let bubble = null;
  let bubble_started = false;
  let stream_done = false;
  let was_aborted = false;
  let done_error_message = null;
  let done_actions = [];
  let done_web_sources = [];
  let meta_chunks = [];
  let citation_ids = [];
  ws.pendingCards = [];           // fresh render queue per turn
  ws.pendingReviewCards = [];     // fresh review-card queue per turn
  ws.pendingFigures = [];         // fresh figure queue per turn
  ws.streaming = true;
  ws.sendBtn.style.display = 'none';
  if (ws.stopBtn) ws.stopBtn.style.display = 'grid';
  if (ws.attachBtn) ws.attachBtn.style.display = 'none';

  const ctrl = new AbortController();
  ws.streamCtrl = ctrl;

  try {
    const res = await fetch(`${API}/sessions/${ws.sessionId}/turns`, {
      method: 'POST',
      headers: { 'Content-Type': 'application/json' },
      body: JSON.stringify({ message: text, client_msg_id: client_msg_id() }),
      signal: ctrl.signal,
    });
    if (!res.ok) throw new Error(`Stream failed: ${res.status}`);
    const reader = res.body.getReader();
    const dec = new TextDecoder();
    let buf = '';
    const consume_line = (line) => {
      if (!line.startsWith('data:')) return;
      try {
        const ev = JSON.parse(line.slice(5).trim());
        if (ev.type === 'delta') {
          if (!bubble_started) {
            core.removeTypingIndicator(ws);
            bubble = core.addStreamingMessage(ws);
            bubble_started = true;
            // real answer streaming now, drop the transient status lines
            const tl = bubble.querySelector('.thinking-line'); if (tl) tl.remove();
            const sl = bubble.querySelector('.tool-status-line'); if (sl) sl.remove();
          }
          fullText += ev.delta || '';
          // convert inline [cit:...] markers to chips live, not only on the
          // final message, so raw citation tags never flash during streaming
          const cit_live = core.renderInlineCitations(fullText, ws);
          let live_md = core.renderMd(cit_live.out);
          cit_live.chips.forEach((chip, i) => { live_md = live_md.split(`@@CIT${i}@@`).join(chip); });
          bubble.innerHTML = core.sanitizeHtml(live_md);
          core.renderMath(ws, false);
          ws.box.scrollTop = ws.box.scrollHeight;
        } else if (ev.type === 'reset') {
          // upstream retried after a stall; drop the partial text so the
          // regenerated answer doesn't get concatenated onto attempt 1
          fullText = '';
          if (bubble_started) bubble.innerHTML = '';
        } else if (ev.type === 'meta') {
          meta_chunks = Array.isArray(ev.chunks) ? ev.chunks : [];
          if (bubble) bubble.dataset.sources = String(meta_chunks.length);
        } else if (ev.type === 'citation') {
          const cid = ev.chunk_id !== undefined ? ev.chunk_id : ev.id;
          if (cid !== undefined && cid !== null && !citation_ids.some((existing) => existing === cid)) {
            citation_ids.push(cid);
          }
        } else if (ev.type === 'thinking') {
          // thinking is intentionally not displayed. single clean output per turn.
          void ev;
        } else if (ev.type === 'tool_call') {
          core.setComposerStatus(ws, core.toolStatusText(ev));
        } else if (ev.type === 'tool_result') {
          core.setComposerStatus(ws, '');
          const sl = bubble && bubble.querySelector('.tool-status-line');
          if (sl) sl.remove();
          if (ev.grade) applyLiveGrade(ws, ev.grade);
          if (ev.name === 'run_probe' && Array.isArray(ev.questions) && ev.questions.length) {
            ws.pendingCards.push({ items: ev.questions, kind: 'probe' });
          } else if (ev.name === 'check' && Array.isArray(ev.questions) && ev.questions.length) {
            // server-orchestrated continue fires its check through this event
            ws.pendingCards.push({ items: ev.questions, kind: 'check' });
          } else if (ev.name === 'start_review' && Array.isArray(ev.review_cards) && ev.review_cards.length) {
            ws.pendingReviewCards = ws.pendingReviewCards.concat(ev.review_cards);
          } else if (ev.name === 'run_final_quiz' && Array.isArray(ev.questions) && ev.questions.length) {
            ws.pendingCards.push({ items: ev.questions, kind: 'final' });
          } else if (ev.name === 'build_plan') {
            // refresh sidebar plan list immediately (don't wait for page reload)
            const nodes = ev.nodes || ev.plan_nodes;
            if (ws.planNodes && Array.isArray(nodes)) {
              ws.planNodes.innerHTML = nodes.map((n) => core.planRowHtml(n, ws)).join('');
            } else { ws.refreshSessionUI().catch(() => {}); }
          } else if (ev.artifact) {
            const a = ev.artifact;
            if (a.kind === 'quiz' && Array.isArray(a.questions)) {
              ws.artifactCounter += 1;
              ws.appendArtifact({
                kind: ARTIFACT_KIND.QUIZ,
                output_id: `tr-quiz-${ws.artifactCounter}`,
                content: { title: a.title || 'Quiz', questions: a.questions },
              });
            } else if (a.kind === 'todo' && Array.isArray(a.items)) {
              ws.artifactCounter += 1;
              ws.appendArtifact({
                kind: ARTIFACT_KIND.TODO,
                output_id: `tr-todo-${ws.artifactCounter}`,
                content: { title: a.title || 'Checklist', items: a.items },
              });
            } else if (a.kind === 'latex') {
              ws.artifactCounter += 1;
              ws.appendArtifact({
                kind: ARTIFACT_KIND.DIAGRAM,
                output_id: `tr-latex-${ws.artifactCounter}`,
                content: { title: a.title || 'LaTeX', source: a.latex || '', diagram_type: 'latex' },
                validation: { status: 'validated' },
              });
            } else if (a.kind === 'figure' && a.html) {
              ws.pendingFigures.push({ title: a.title || 'Figure', html: a.html });
            }
          }
        } else if (ev.type === 'buffered_text') {
          // buffered mode (SAGE_STREAMING=false): the full reply arrives as one
          // event. render it immediately, not as a fake-typing stream. the
          // polished word-entrance on the persisted message plays below.
          const ev_text = String(ev.text || '');
          if (ev_text) {
            if (!bubble_started) {
              core.removeTypingIndicator(ws);
              bubble = core.addStreamingMessage(ws);
              bubble_started = true;
            }
            fullText = dedupeQuestionText(ws, ev_text); // drop the check question restated in prose
            bubble.innerHTML = core.sanitizeHtml(core.renderMd(fullText));
            core.renderMath(ws, false);
            ws.box.scrollTop = ws.box.scrollHeight;
          }
        } else if (ev.type === 'done') {
          stream_done = true;
          if (Array.isArray(ev.actions)) done_actions = ev.actions;
          if (Array.isArray(ev.web_sources)) done_web_sources = ev.web_sources;
        } else if (ev.type === 'error') {
          stream_done = true;
          done_error_message = ev.message || 'Generation failed';
        }
      } catch (_) { /* a malformed frame never kills the stream */ }
    };
    while (!stream_done) {
      // inactivity watchdog: heartbeats arrive every 15s, so 45s of silence
      // means the connection died half-open (mobile network switch, tunnel
      // drop). a bare reader.read() would hang forever and the spinner with
      // it; abort and surface a retryable error instead.
      const inactivity_abort = new AbortController();
      const watchdog = setTimeout(() => inactivity_abort.abort(), 45000);
      ws.streamCtrl = ctrl; // keep the stop button wired to the real abort
      let result;
      try {
        result = await Promise.race([
          reader.read(),
          new Promise((_, rej) => inactivity_abort.signal.addEventListener('abort',
            () => rej(Object.assign(new Error('Connection stalled'), { name: 'WatchdogAbort' })))),
        ]);
      } finally {
        clearTimeout(watchdog);
      }
      const { done, value } = result;
      if (done) { buf += dec.decode(); break; }
      buf += dec.decode(value, { stream: true });
      const lines = buf.split('\n');
      buf = lines.pop();
      lines.forEach(consume_line);
    }
    if (buf.trim()) consume_line(buf);
  } catch (e) {
    was_aborted = e.name === 'AbortError';
    if (!was_aborted) {
      // watchdog or network failure: kill the underlying fetch so the server
      // sees the disconnect and cancels its generation instead of running on
      core.removeTypingIndicator(ws);
      try { ctrl.abort(); } catch (_) { /* noop */ }
      bubble = bubble_started ? bubble : core.addStreamingMessage(ws);
      bubble.innerHTML = `<div style="color:var(--love)">${core.esc(e.name === 'WatchdogAbort' ? 'Connection stalled. Check your network and try again.' : 'Connection error')}</div>`;
    }
  }

  // buffered reply was already rendered in full above; the polished .word
  // entrance on the final message plays once we swap it in below.
  ws.streaming = false;
  ws.streamCtrl = null;
  ws.sendBtn.style.display = '';
  if (ws.stopBtn) ws.stopBtn.style.display = 'none';
  if (ws.attachBtn) ws.attachBtn.style.display = '';
  core.setComposerStatus(ws, '');
  core.removeTypingIndicator(ws);
  const streamingEl = ws.box.querySelector('#streaming-msg');
  if (streamingEl) streamingEl.remove();
  // safety: strip any leftover per-word animation spans from live messages
  ws.box.querySelectorAll('.stream-word').forEach((sp) => {
    const txt = document.createTextNode(sp.textContent);
    sp.replaceWith(txt);
  });

  let assistant_msg = null;
  const already_rendered = !!fullText && (bubble_started || (ws.box.querySelector('#streaming-msg') !== null));
  if (fullText) {
    // drop any check/probe question the model restated in prose. the card
    // below renders it once. also covers the streaming path (deltas appended
    // raw), not just buffered_text.
    fullText = dedupeQuestionText(ws, fullText);
    assistant_msg = core.addMessage(ws, 'assistant', fullText, { no_word_anim: already_rendered });
  } else if (was_aborted) {
    // user pressed stop: no message, the partial text stays as-is
  } else if (done_error_message) {
    assistant_msg = core.addMessage(ws, 'assistant', core.esc(`Error: ${done_error_message}`));
  } else if (ws.pendingCards.length || ws.pendingReviewCards.length || ws.pendingFigures.length
      || (Array.isArray(done_actions) && done_actions.length)
      || (Array.isArray(done_web_sources) && done_web_sources.length)) {
    // server-only turns (hidden continue, tool-only probe rounds) legitimately
    // carry no prose: the cards/actions below ARE the turn, no dead-end bubble
  } else {
    assistant_msg = core.addMessage(ws, 'assistant', 'Sage could not produce a response. Please try again.');
  }
  if (assistant_msg) {
    core.appendCitationChips(assistant_msg, citation_ids, meta_chunks);
    core.appendWebSourceChips(assistant_msg, done_web_sources);
    // follow-up actions the model emitted render as buttons directly under the
    // reply so a continue stays close to the text it follows.
    if (Array.isArray(done_actions) && done_actions.length) {
      core.appendActionChips(ws, assistant_msg, done_actions);
    }
    core.renderMath(ws, true);
  }

  // render queued quiz/check cards after the response so the interactive
  // artifact follows the narration (and the question restated in prose above
  // was deduped away). fixes "card appears before the reply" ordering.
  if (ws.pendingReviewCards.length) {
    const rc = ws.pendingReviewCards;
    ws.pendingReviewCards = [];
    startReviewFromCards(ws, rc);
  }
  if (ws.pendingFigures.length) {
    const figs = ws.pendingFigures;
    ws.pendingFigures = [];
    figs.forEach(({ title, html }, fi) => {
      const wrap = document.createElement('div');
      wrap.className = 'probe-wrap figure-wrap';
      const card = buildFigureCard({ content: { title, html } }, { number: fi + 1 });
      wrap.appendChild(card);
      ws.box.appendChild(wrap);
      core.showCard(card);
    });
  }
  if (ws.pendingCards.length) {
    const batches = ws.pendingCards;
    ws.pendingCards = [];
    // cards are the lesson's rhythm: after prose, the interactive questions
    // render immediately below the reply. no extra continue gate in between.
    batches.forEach(({ items, kind }) => startProbeBatch(ws, items, kind));
  }
  if (ws.pendingProbeReply) {
    const reply = ws.pendingProbeReply;
    ws.pendingProbeReply = null;
    ws.queueProbeReply(reply);
  }

  // chip dimming: quick chips disabled during streaming, restored after
  if (ws.quickChips) ws.quickChips.querySelectorAll('.quick-chip').forEach((b) => { b.disabled = false; });

  if (ws.sessionId && first_turn) {
    fetch(`${API}/sessions/${ws.sessionId}/title`, { method: 'POST' })
      .then(() => ws.refreshSessionsList()).catch(() => {});
  }
  // sync sidebar plan checklist + completion UI with the server after every turn
  ws.refreshSessionUI();
}

// queue a probe reply: if a turn is streaming, poll until it finishes, then send.
// (the pending_probe_reply flush inside sendMessage can miss if submit() fires
// after its finally block has already run.)
export function queueProbeReply(ws, text) {
  if (ws.streaming) {
    const waiter = setInterval(() => {
      if (!ws.streaming) {
        clearInterval(waiter);
        ws.input.value = text;
        sendMessage(ws);
      }
    }, 250);
    ws._probeWaiters = ws._probeWaiters || [];
    ws._probeWaiters.push(waiter);
    return;
  }
  ws.input.value = text;
  sendMessage(ws);
}
