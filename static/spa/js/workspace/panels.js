/* sage spa workspace panels: mastery sidebar, sessions list, files rail,
   quick chips, completion CTA, ask-your-own-questions mode, and the
   upload/attach modals. faithful port of the old sage-workspace.html panels. */

import { API, escAttr, phaseLabel } from './core.js';
import { escapeHtml as esc } from '../dom.js';

// ---- mastery panel ---------------------------------------------------------

export async function renderMasteryPanel(ws) {
  if (!ws.sessionId) return;
  const panel = ws.masteryPanel;
  const body = ws.masteryBody;
  if (!panel || !body) return;
  try {
    const res = await fetch(`${API}/sessions/${ws.sessionId}/mastery`, { method: 'POST' });
    const data = await res.json().catch(() => ({ topics: [] }));
    const topics = Array.isArray(data.topics) ? data.topics : [];
    if (!topics.length) { panel.hidden = true; body.innerHTML = ''; return; }
    panel.hidden = false;
    body.innerHTML = '';
    // plan rows tint by their topic's mastery estimate
    ws.lastMasteryByLabel = {};
    topics.forEach((t) => {
      ws.lastMasteryByLabel[(t.label || t.topic || '').toLowerCase()] = t.confidence;
    });
    topics.forEach((t) => {
      const pct = Math.max(0, Math.min(100, Math.round((t.confidence || 0) * 100)));
      const row = document.createElement('div');
      row.className = 'mastery-row' + (t.fading ? ' fading' : '');
      const retr = t.retrievability != null ? Math.round(t.retrievability * 100) : null;
      const meta = t.fading
        ? '<span class="mastery-fade-dot" title="fading, review soon"></span> fading'
        : (retr != null ? `${retr}% retention` : `${pct}%`);
      row.innerHTML =
        `<div class="mastery-row__head">` +
          `<span class="mastery-row__label" title="${escAttr(t.label)}">${esc(t.label)}</span>` +
          `<span class="mastery-row__meta">${meta}</span>` +
        `</div>` +
        `<div class="mastery-bar"><div class="mastery-bar__fill" style="width:${pct}%"></div></div>`;
      body.appendChild(row);
    });
  } catch (_) { /* non-fatal */ }
}

// ---- sessions list (sidebar) ------------------------------------------------

export async function loadSessionsList(ws) {
  try {
    const res = await fetch(`${API}/sessions`);
    const sessions = await res.json();
    const SIDEBAR_CAP = 10;
    const shown = sessions.slice(0, SIDEBAR_CAP);
    const overflow = sessions.length - shown.length;
    ws.sessionsList.innerHTML =
      shown.map((s) => {
        const active = s.id === ws.sessionId ? ' active' : '';
        const title = esc(s.title || s.goal || 'Untitled');
        const phase = esc(phaseLabel(s.phase));
        return `<div class="sidebar__item${active}" data-session-id="${escAttr(s.id)}" role="link" tabindex="0">` +
          `<span class="sidebar__item-badge" data-phase="${escAttr(s.phase)}">${phase}</span>` +
          `<span class="sidebar__item-text">${title}</span></div>`;
      }).join('') +
      (overflow > 0
        ? `<a href="#/sessions" class="sidebar__item" style="color:var(--meta);font-style:italic">+${overflow} more. view all</a>`
        : '');
  } catch (_) { /* sidebar list is optional */ }
}

// ---- files rail (sidebar files section) -------------------------------------

export async function refreshFilesList(ws) {
  try {
    const r = await fetch(`${API}/files`);
    if (!r.ok) return;
    const data = await r.json();
    const list = Array.isArray(data) ? data : (data.files || data);
    if (!ws.filesList) return;
    if (!list.length) {
      ws.filesList.innerHTML = '<div style="padding:8px 12px;font-size:13px;color:var(--meta)">No files uploaded</div>';
      return;
    }
    ws.filesList.innerHTML = list.map((f) => {
      const name = esc(f.display_name || f.storage_name || 'file');
      const chunks = f.num_chunks || 0;
      const status = f.status === 'ready' ? 'ready' : (f.status === 'failed' || f.status === 'error' ? 'error' : '');
      return `<div class="sidebar__item" data-file-id="${escAttr(f.id)}" role="button" tabindex="0" aria-label="file ${name}">` +
        `<span class="sidebar__item-dot ${status}"></span>` +
        `<span class="sidebar__item-text">${name}</span>` +
        `<span class="sidebar__item-meta">${chunks} chunks</span></div>`;
    }).join('');
  } catch (_) { /* files list is optional */ }
}

// ---- file viewer (right rail) ------------------------------------------------

export function renderFileTab(ws) {
  ws.fileViewerEl.innerHTML = '';
  const files = (ws.currentSessionFiles || []).filter((f) => f && f.id);
  if (!files.length) {
    ws.fileViewerEl.innerHTML = '<div class="file-viewer__empty">No files in this session. Upload a file and Sage will teach from it here.</div>';
    return;
  }
  files.forEach((f) => {
    const row = document.createElement('button');
    row.type = 'button';
    row.className = 'file-viewer__item' + (f.id === ws.selectedFileId ? ' active' : '');
    row.innerHTML =
      `<span class="file-viewer__item-name">${esc(f.display_name || 'Untitled')}</span>` +
      `<span class="file-viewer__chips">${f.num_chunks || 0} chunk${f.num_chunks === 1 ? '' : 's'}</span>`;
    row.onclick = () => { ws.selectedFileId = f.id; renderFileTab(ws); loadFileContent(ws, f); };
    ws.fileViewerEl.appendChild(row);
  });
  ws.fileViewerEl.appendChild(document.createElement('div')); /* spacing */
}

export async function loadFileContent(ws, file) {
  const doc = document.createElement('div');
  doc.className = 'file-viewer__doc';
  doc.textContent = 'Loading…';
  const prior = ws.fileViewerEl.querySelector('.file-viewer__doc');
  if (prior) prior.remove();
  ws.fileViewerEl.appendChild(doc);
  try {
    if (/pdf/i.test(file.mime_type || '') || /\.pdf$/i.test(file.display_name || '')) {
      const iframe = document.createElement('iframe');
      iframe.className = 'file-viewer__pdf';
      iframe.src = `${API}/files/${file.id}/download`;
      iframe.title = file.display_name || 'PDF';
      iframe.setAttribute('aria-label', file.display_name || 'PDF document');
      doc.textContent = '';
      doc.appendChild(iframe);
    } else {
      const res = await fetch(`${API}/files/${file.id}/content`);
      if (!res.ok) throw new Error('fetch failed');
      const data = await res.json();
      doc.textContent = (data.text || '').trim() || '(no extractable text)';
    }
  } catch (_) {
    doc.textContent = 'Could not load the file content.';
  }
}

// ---- quick chips (phase-aware composer suggestions) -------------------------

export function setQuickChips(ws, chips) {
  if (!ws.quickChips || !Array.isArray(chips)) return;
  // exit animation: fade existing chips out before replacing
  const existing = ws.quickChips.querySelectorAll('.quick-chip');
  if (existing.length && chips.length) {
    existing.forEach((b) => b.classList.add('chip-out'));
    setTimeout(() => renderChips(ws, chips), 180);
    return;
  }
  renderChips(ws, chips);
}

export function renderChips(ws, chips) {
  if (!ws.quickChips) return;
  ws.currentQuickChips = chips;
  ws.quickChips.innerHTML = '';
  chips.forEach((c, i) => {
    if (!c || !c.label) return;
    const btn = document.createElement('button');
    btn.type = 'button';
    btn.className = 'quick-chip' + (c.primary ? ' quick-chip--primary' : '');
    btn.textContent = c.label;
    if (i === 0 && chips.length > 1) btn.classList.add('quick-chip--primary');
    btn.onclick = () => {
      if (ws.streaming) return;
      if (c.action === 'focus') { ws.input.focus(); return; }
      if (c.action === 'ask') { openAskMode(ws); return; }
      ws.input.value = c.prompt || c.label;
      ws.sendMessage();
    };
    ws.quickChips.appendChild(btn);
  });
}

export function refreshChipsForPhase(ws) {
  // chips are bot-driven only, nothing hardcoded by phase. cleared after each
  // turn until the model emits new record_step_actions.
  setQuickChips(ws, []);
  // "you ask the questions" entry: always available once a lesson is underway.
  const phase = (ws.phaseBadge ? ws.phaseBadge.dataset.phase : '').toLowerCase();
  if (['probe', 'plan', 'teach', 'remediate', 'check', 'final_quiz', 'complete'].includes(phase) && ws.sessionId) {
    setQuickChips(ws, [{ label: 'Ask your own questions', prompt: '', action: 'ask' }]);
  }
}

// ---- completion state (CTA hub replaces composer when phase === complete) ---

export function updateCompletionState(ws) {
  const phase = (ws.phaseBadge ? ws.phaseBadge.dataset.phase : '').toLowerCase();
  const cta = ws.completionCta;
  const inputBar = ws.inputBar;
  if (!cta) return;
  if (phase === 'complete' && !ws.completionDismissed) {
    cta.classList.add('visible');
    if (inputBar) inputBar.style.display = 'none';
    buildLessonSummary(ws);
  } else {
    cta.classList.remove('visible');
    if (inputBar) inputBar.style.display = '';
  }
}

export async function buildLessonSummary(ws) {
  // render the summary once, inline in the chat
  if (ws.box.querySelector('.summary-card')) return;
  try {
    const res = await fetch(`${API}/sessions/${ws.sessionId}`);
    const data = await res.json();
    const plan = data.plan || [];
    const doneNodes = plan.filter((n) => n.status === 'done').map((n) => n.title);
    if (!doneNodes.length) return;
    const card = document.createElement('div');
    card.className = 'summary-card msg';
    card.innerHTML =
      `<div class="msg__role">Sage</div><h4>What you learned</h4>` +
      `<ul>${doneNodes.map((t) => `<li>${esc(t)}</li>`).join('')}</ul>`;
    ws.box.appendChild(card);
    card.scrollIntoView({ block: 'nearest', behavior: 'smooth' });
  } catch (_) { /* summary is optional */ }
}

export function continueChatAfterLesson(ws) {
  ws.completionDismissed = true;
  updateCompletionState(ws);
  if (ws.input) ws.input.focus();
}

export function reviewLessonSummary(ws) {
  buildLessonSummary(ws);
}

export function startNewLesson() {
  // in the SPA, "new lesson" goes home
  window.location.hash = '#/';
}

// ---- ask-your-own-questions mode --------------------------------------------

export function openAskMode(ws) {
  if (!ws.sessionId) { ws.core.setComposerError(ws, 'Select a session first.'); return; }
  const wrap = document.createElement('div');
  wrap.className = 'probe-wrap';
  const close = document.createElement('button');
  close.type = 'button';
  close.className = 'probe-close';
  close.setAttribute('aria-label', 'Dismiss');
  close.textContent = '\u00d7';
  close.onclick = () => wrap.remove();
  wrap.appendChild(close);
  const card = document.createElement('article');
  card.className = 'artifact-card';
  card.dataset.kind = 'quiz';
  const header = document.createElement('header');
  header.className = 'artifact-card__header';
  const marker = document.createElement('span');
  marker.className = 'artifact-card__marker';
  marker.textContent = 'YOU ASK';
  const title = document.createElement('h3');
  title.className = 'artifact-card__title';
  title.textContent = 'Ask your own questions';
  header.appendChild(marker); header.appendChild(title);
  const body = document.createElement('div');
  body.className = 'artifact-card__content';
  const prompt = document.createElement('div');
  prompt.className = 'artifact-card__quiz-qtext typed';
  prompt.textContent = 'Write TWO questions over what you just learned. Sage will answer each and grade whether it hits the key facts.';
  const q1 = document.createElement('textarea');
  q1.className = 'ask-card__input'; q1.placeholder = 'Question 1';
  const q2 = document.createElement('textarea');
  q2.className = 'ask-card__input'; q2.placeholder = 'Question 2';
  const send = document.createElement('button');
  send.type = 'button'; send.className = 'probe-send ask-card__send';
  send.textContent = 'Submit questions';
  const result = document.createElement('div');
  result.className = 'ask-card__result'; result.hidden = true;
  body.appendChild(prompt); body.appendChild(q1); body.appendChild(q2); body.appendChild(send);
  card.appendChild(header); card.appendChild(body); card.appendChild(result);
  wrap.appendChild(card);
  send.onclick = async () => {
    const questions = [q1.value.trim(), q2.value.trim()];
    if (!questions[0] || !questions[1]) { ws.core.setComposerError(ws, 'Enter both questions first.'); return; }
    send.disabled = true; send.textContent = 'Grading…';
    try {
      const res = await fetch(`${API}/sessions/${ws.sessionId}/learner-questions`, {
        method: 'POST', headers: { 'Content-Type': 'application/json' },
        body: JSON.stringify({ questions }),
      });
      if (!res.ok) throw new Error('ask failed');
      const data = await res.json();
      const items = Array.isArray(data.questions) ? data.questions : [];
      result.innerHTML = '';
      items.forEach((item) => {
        const row = document.createElement('div');
        row.className = 'ask-card__result-item';
        row.innerHTML =
          `<div class="artifact-card__quiz-qtext typed">${esc(item.question || '')}</div>` +
          `<div class="ask-card__coverage" data-c="${esc(item.coverage || 'partial')}">${esc(item.coverage || 'partial')}</div>` +
          `<div style="font-size:13px;color:var(--fg-2)">${esc(item.answer || '')}</div>` +
          `<div style="font-size:12px;color:var(--muted)"><em>${esc(item.feedback || '')}</em></div>`;
        result.appendChild(row);
      });
      result.hidden = false;
    } catch (_) {
      ws.core.setComposerError(ws, 'Could not grade your questions. Try again.');
      send.disabled = false; send.textContent = 'Submit questions';
      return;
    }
    send.textContent = 'Done';
    ws.box.scrollTop = ws.box.scrollHeight;
  };
  ws.box.appendChild(wrap);
  ws.box.scrollTop = ws.box.scrollHeight;
  ws.core.showCard(card);
}

// ---- grounding mode toggle ---------------------------------------------------

export async function setGroundingMode(ws, mode) {
  if (!ws.sessionId) {
    ws.core.setComposerError(ws, 'Create a session first.');
    setTimeout(() => ws.core.clearComposerError(ws), 3000);
    return;
  }
  try {
    const r = await fetch(`${API}/sessions/${encodeURIComponent(ws.sessionId)}`, {
      method: 'PATCH',
      headers: { 'Content-Type': 'application/json' },
      body: JSON.stringify({ grounding_mode: mode }),
    });
    if (!r.ok) throw new Error(`Failed to switch mode: ${r.status}`);
    ws.currentGrounding = mode;
    const btn = ws.modeBtn;
    if (btn) { btn.dataset.mode = mode; btn.textContent = mode === 'strict' ? 'mode: strict' : 'mode: normal'; }
    const badge = ws.phaseBadge;
    if (badge) badge.dataset.grounding = mode;
    // mode changes confirm through the toast, not a toolbar status line: the
    // composer toolbar no longer carries status text in the remake.
    ws.core.showComposerToast(ws, mode === 'strict' ? 'Strict grounding: only your files.' : 'Grounded: sources and general knowledge.');
  } catch (e) {
    ws.core.setComposerError(ws, (e && e.message) ? e.message : 'Could not switch mode.');
    setTimeout(() => ws.core.clearComposerError(ws), 3000);
  }
}

export function toggleGroundingMode(ws) {
  setGroundingMode(ws, ws.currentGrounding === 'strict' ? 'grounded' : 'strict');
}

export function enableStrictMode(ws) {
  ws.core.showComposerToast(ws, '');
  setGroundingMode(ws, 'strict');
}

// ---- upload modal -------------------------------------------------------------

export function createUploadModal(ws) {
  const modal = document.createElement('div');
  modal.className = 'modal';
  modal.id = 'upload-modal';
  modal.setAttribute('aria-hidden', 'true');
  modal.innerHTML = `
    <div class="modal_backdrop" id="upload-backdrop"></div>
    <div class="modal_dialog" role="dialog" aria-modal="true" aria-label="Upload files">
      <div class="modal_head">
        <div class="modal_title">Upload files</div>
        <button class="icon-btn" id="upload-close" aria-label="Close upload" type="button">
          <svg width="16" height="16" viewBox="0 0 16 16" fill="none"><path d="M4 4l8 8M12 4L4 12" stroke="currentColor" stroke-width="1.4" stroke-linecap="round"/></svg>
        </button>
      </div>
      <p class="modal_hint">PDF, DOCX, PPTX, MD, TEX, TXT. Drag and drop or click to select. Multiple files allowed.</p>
      <div class="upload_zone" id="upload-zone" role="button" tabindex="0" aria-label="Upload drop zone">
        <div class="upload_zone_title">Drag and drop files here</div>
        <div class="upload_zone_hint">or click to browse. PDF, DOCX, PPTX, MD, TEX, TXT</div>
      </div>
      <div class="upload_list" id="upload-list" aria-live="polite"></div>
      <div class="modal_actions">
        <button class="btn btn_ghost" id="upload-cancel" type="button">Cancel</button>
        <button class="btn btn_primary" id="upload-submit" type="button" disabled>Upload</button>
      </div>
      <div id="upload-status" class="modal_hint" aria-live="polite"></div>
    </div>`;
  document.body.appendChild(modal);
  return modal;
}

export function createAttachModal(ws) {
  const modal = document.createElement('div');
  modal.className = 'modal';
  modal.id = 'attach-modal';
  modal.setAttribute('aria-hidden', 'true');
  modal.innerHTML = `
    <div class="modal_backdrop" id="attach-backdrop"></div>
    <div class="modal_dialog" role="dialog" aria-modal="true" aria-label="Attach files to session">
      <div class="modal_head">
        <div class="modal_title">Attach files</div>
        <button class="icon-btn" id="attach-close" aria-label="Close attach" type="button">
          <svg width="16" height="16" viewBox="0 0 16 16" fill="none"><path d="M4 4l8 8M12 4L4 12" stroke="currentColor" stroke-width="1.4" stroke-linecap="round"/></svg>
        </button>
      </div>
      <p class="modal_hint">Select files from your library to attach to this session.</p>
      <div class="attach_library_list" id="attach-library-list" aria-live="polite"></div>
      <div class="attach_upload_row">
        <button class="btn btn_ghost" id="attach-upload-btn" type="button">Upload new files</button>
      </div>
      <div class="modal_actions">
        <button class="btn btn_ghost" id="attach-cancel" type="button">Cancel</button>
        <button class="btn btn_primary" id="attach-submit" type="button" disabled>Attach</button>
      </div>
      <div id="attach-status" class="modal_hint" aria-live="polite"></div>
    </div>`;
  document.body.appendChild(modal);
  return modal;
}

// ---- hidden file input (drag-drop / click-to-browse) -------------------------

export function createFileInput() {
  const input = document.createElement('input');
  input.type = 'file';
  input.id = 'file-input';
  input.hidden = true;
  input.multiple = true;
  input.accept = '.pdf,.docx,.pptx,.md,.txt,.tex';
  document.body.appendChild(input);
  return input;
}
