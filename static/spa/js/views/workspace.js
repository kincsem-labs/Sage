/* sage spa workspace view. the teaching surface: session panel (plan, mastery,
   sessions, files), chat flow with the SSE turn engine, quick chips, completion
   CTA, and a right-rail file viewer. faithful port of sage-workspace.html, but
   artifacts render inline in the chat (the old right-rail append target was a
   no-op shim that silently dropped them). all state lives on a single `ws`
   context so nothing leaks across navigations. */

import { el } from '../dom.js';
import { arrive } from '../motion.js';
import { API, phaseLabel, createCore, ensureMermaid } from '../workspace/core.js';
import { appendArtifact, startProbeBatch, renderAnsweredQuestions, stripAllQuestions } from '../workspace/cards.js';
import { sendMessage, queueProbeReply } from '../workspace/turn.js';
import {
  renderMasteryPanel, loadSessionsList, renderFileTab, loadFileContent,
  refreshChipsForPhase, updateCompletionState, buildLessonSummary,
  continueChatAfterLesson, reviewLessonSummary, startNewLesson,
  toggleGroundingMode,
  createUploadModal, createAttachModal, createFileInput,
} from '../workspace/panels.js';

function ensureStyles() {
  if (document.getElementById('workspace-css')) return;
  const link = document.createElement('link');
  link.id = 'workspace-css';
  link.rel = 'stylesheet';
  link.href = 'css/workspace.css';
  document.head.appendChild(link);
}

export default function mount(root, ctx) {
  ensureStyles();
  // the remake: the workspace keeps its own session panel (plan, sessions,
  // files) beside the chat. the masthead nav stays put above it.
  // lazy-load the diagram renderer so plans/quizzes are ready when they land.
  ensureMermaid();

  const sid = ctx.query.get('session');

  // ---- dom skeleton -------------------------------------------------------
  const panel = el('aside', { class: 'ws-panel', id: 'ws-panel', 'aria-label': 'Session' }, [
    el('div', { class: 'ws-panel__head' }, [
      el('span', { class: 'ws-panel__title', text: 'Session' }),
      el('button', { class: 'icon-btn', id: 'ws-panel-close', type: 'button', 'aria-label': 'Hide session panel', html: '<svg width="14" height="14" viewBox="0 0 14 14" fill="none"><path d="M9 3L5 7l4 4" stroke="currentColor" stroke-width="1.4" stroke-linecap="round"/></svg>' }),
    ]),
    el('div', { class: 'ws-session-head' }, [
      el('span', { class: 'ws-session-head__title', id: 'session-title', text: 'Loading…' }),
      el('span', { class: 'phase-badge', id: 'phase-badge', text: 'setup' }),
    ]),
    el('div', { class: 'sidebar__section open', id: 'plan-section' }, [
      el('button', { class: 'sidebar__header', id: 'plan-toggle', type: 'button', 'aria-expanded': 'true' }, [
        el('span', { text: 'Plan' }),
        el('svg', { class: 'sidebar__chevron', width: 14, height: 14, viewBox: '0 0 14 14', fill: 'none', html: '<path d="M4 5.5l3 3 3-3" stroke="currentColor" stroke-width="1.2" stroke-linecap="round"/>' }),
      ]),
      el('div', { class: 'sidebar__list', id: 'plan-nodes' }),
    ]),
    el('section', { class: 'mastery-panel', id: 'mastery-panel', hidden: '' }, [
      el('div', { class: 'mastery-panel__title', title: "A model-derived estimate from the checks you've answered, not a grade.", text: 'Estimated mastery' }),
      el('div', { class: 'mastery-panel__body', id: 'masteryBody' }),
    ]),
    el('div', { class: 'sidebar__section open' }, [
      el('button', { class: 'sidebar__header', type: 'button', 'aria-expanded': 'true' }, [
        el('span', { text: 'Sessions' }),
        el('svg', { class: 'sidebar__chevron', width: 14, height: 14, viewBox: '0 0 14 14', fill: 'none', html: '<path d="M4 5.5l3 3 3-3" stroke="currentColor" stroke-width="1.2" stroke-linecap="round"/>' }),
      ]),
      el('div', { class: 'sidebar__list', id: 'sessions-list' }),
    ]),
    el('div', { class: 'sidebar__section open' }, [
      el('button', { class: 'sidebar__header', type: 'button', 'aria-expanded': 'true' }, [
        el('span', { text: 'Files' }),
        el('svg', { class: 'sidebar__chevron', width: 14, height: 14, viewBox: '0 0 14 14', fill: 'none', html: '<path d="M4 5.5l3 3 3-3" stroke="currentColor" stroke-width="1.2" stroke-linecap="round"/>' }),
      ]),
      el('div', { class: 'sidebar__list', id: 'files-list' }),
      el('button', { class: 'sidebar__action', id: 'upload-btn', type: 'button', text: '+ Upload files' }),
      el('button', { class: 'sidebar__action', id: 'library-attach-btn', type: 'button', text: 'Attach from library' }),
    ]),
  ]);

  const messages = el('div', { class: 'chat__messages', id: 'messages', role: 'log', 'aria-live': 'polite', 'aria-label': 'Conversation' });
  const quickChips = el('div', { class: 'quick-chips', id: 'quick-chips', 'aria-label': 'Quick replies' });
  const completionCta = el('div', { class: 'completion-cta', id: 'completion-cta' }, [
    el('button', { class: 'btn-hub', id: 'cta-review', type: 'button', text: 'Review summary' }),
    el('button', { class: 'btn-hub', id: 'cta-continue', type: 'button', style: 'background:var(--surface-raised);color:var(--fg);border:1px solid var(--muted)', text: 'Continue chat' }),
    el('button', { class: 'btn-hub', id: 'cta-new', type: 'button', style: 'background:var(--surface-raised);color:var(--fg);border:1px solid var(--muted)', text: 'Start a new lesson' }),
  ]);
  // the remake: no status text in the composer toolbar. agent activity lives
  // in the chat flow, inside the typing indicator, where the reply lands.
  const modeBtn = el('button', { class: 'mode-btn', id: 'mode-btn', type: 'button', dataset: { mode: 'grounded' }, title: 'Toggle: strict keeps to your files, normal adds general knowledge and web search', text: 'mode: normal' });
  const composerToolbar = el('div', { class: 'composer-toolbar', role: 'toolbar', 'aria-label': 'Composer' }, [modeBtn]);
  const input = el('textarea', { class: 'input-bar__textarea', id: 'message-input', placeholder: 'Reply to Sage…', rows: '1', 'aria-label': 'Message' });
  const attachBtn = el('button', { class: 'icon-btn', id: 'attach-btn', type: 'button', 'aria-label': 'Attach', style: 'width:28px;height:28px;color:var(--meta)', html: '<svg width="18" height="18" viewBox="0 0 18 18" fill="none" aria-hidden="true"><path d="M15 9l-5.3 5.3a3.5 3.5 0 01-5-5L10.7 3.3a2.3 2.3 0 013.3 3.3L9 11.6a1.2 1.2 0 01-1.6-1.6L12.7 5" stroke="currentColor" stroke-width="1.3" stroke-linecap="round" stroke-linejoin="round"/></svg>' });
  const stopBtn = el('button', { class: 'input-bar__stop', id: 'stop-btn', type: 'button', 'aria-label': 'Stop generating', html: '<svg width="18" height="18" viewBox="0 0 18 18" fill="none"><rect x="4" y="4" width="10" height="10" rx="2" fill="currentColor"/></svg>' });
  const sendBtn = el('button', { class: 'input-bar__send', id: 'send-btn', type: 'button', 'aria-label': 'Send', html: '<svg width="18" height="18" viewBox="0 0 18 18" fill="none"><path d="M3 9l12-6-5 12v-6H3z" fill="currentColor"/></svg>' });
  const inputWrapper = el('div', { class: 'input-bar__wrapper' }, [input, el('div', { class: 'input-bar__actions' }, [attachBtn, stopBtn, sendBtn])]);
  const composerError = el('div', { class: 'composer-error', id: 'composer-error', role: 'status', 'aria-live': 'polite', hidden: '' });
  const composerToast = el('div', { class: 'composer-toast', id: 'composer-toast', role: 'status', 'aria-live': 'polite', hidden: '' });
  const inputBar = el('div', { class: 'input-bar' }, [composerToolbar, inputWrapper, composerError, composerToast]);
  const chat = el('div', { class: 'chat', id: 'chat' }, [messages, quickChips, completionCta, inputBar]);

  const fileViewer = el('div', { class: 'file-viewer', id: 'fileViewer' }, [
    el('div', { class: 'file-viewer__empty', text: 'No files in this session. Upload a file and Sage will teach from it here.' }),
  ]);
  const rail = el('aside', { class: 'diagram-panel closed', id: 'diagramPanel', 'aria-label': 'File viewer' }, [
    el('div', { class: 'diagram-panel__header' }, [
      el('div', { class: 'diagram-panel__title' }, [el('span', { text: 'File' })]),
      el('button', { class: 'icon-btn', id: 'closeDiagram', type: 'button', 'aria-label': 'Close file viewer', style: 'width:28px;height:28px', html: '<svg width="16" height="16" viewBox="0 0 16 16" fill="none"><path d="M4 4l8 8M12 4L4 12" stroke="currentColor" stroke-width="1.2" stroke-linecap="round"/></svg>' }),
    ]),
    fileViewer,
  ]);

  const wsMain = el('div', { class: 'ws-main' }, [chat]);
  const workspace = el('div', { class: 'workspace' }, [panel, wsMain, rail]);
  root.appendChild(workspace);
  // the router's viewIn already carries the whole surface in as one piece;
  // no extra entrance here.

  // ---- shared context -----------------------------------------------------
  const ws = {
    root, ctx,
    sessionId: sid,
    sessionGoal: '',
    currentSessionFiles: [],
    streaming: false,
    streamCtrl: null,
    artifacts: [],
    artifactCounter: 0,
    last_math_typeset: 0,
    lastMasteryByLabel: {},
    pendingCards: [],
    pendingReviewCards: [],
    pendingFigures: [],
    pendingProbeReply: null,
    currentGrounding: 'grounded',
    selectedFileId: null,
    completionDismissed: false,
    currentQuickChips: [],
    _probeWaiters: [],
    // dom refs
    box: messages, input, sendBtn, stopBtn, attachBtn,
    composerError, composerToast, quickChips,
    phaseBadge: root.querySelector('#phase-badge'),
    sessionTitle: root.querySelector('#session-title'),
    planNodes: root.querySelector('#plan-nodes'),
    planSection: root.querySelector('#plan-section'),
    planToggle: root.querySelector('#plan-toggle'),
    masteryPanel: root.querySelector('#mastery-panel'),
    masteryBody: root.querySelector('#masteryBody'),
    sessionsList: root.querySelector('#sessions-list'),
    filesList: root.querySelector('#files-list'),
    fileViewerEl: fileViewer,
    railEl: rail,
    completionCta, inputBar, modeBtn, panel,
  };

  // method bindings (core/cards/turn/panels call these on ws)
  ws.core = createCore(ws);
  ws.sendMessage = () => sendMessage(ws);
  ws.queueProbeReply = (text) => queueProbeReply(ws, text);
  ws.appendArtifact = (envelope) => appendArtifact(ws, envelope);
  ws.refreshSessionsList = () => loadSessionsList(ws);
  ws.openPlanSection = () => {
    ws.planSection.classList.add('open');
    ws.planToggle.setAttribute('aria-expanded', 'true');
  };
  ws.refreshSessionUI = async () => {
    if (!ws.sessionId) return;
    try {
      const res = await fetch(`${API}/sessions/${ws.sessionId}`);
      const data = await res.json();
      const sess = data.session || data;
      if (ws.phaseBadge && sess.phase) {
        ws.phaseBadge.textContent = phaseLabel(sess.phase);
        ws.phaseBadge.dataset.phase = sess.phase;
      }
      if (Array.isArray(data.plan) && data.plan.length) {
        ws.planNodes.innerHTML = data.plan.map((n) => ws.core.planRowHtml(n, ws)).join('');
      }
      updateCompletionState(ws);
      renderMasteryPanel(ws);
    } catch (_) { /* non-fatal */ }
  };

  // ---- rail + panel toggles ----------------------------------------------
  const openRail = () => { rail.classList.remove('closed'); };
  const closeRail = () => { rail.classList.add('closed'); };
  root.querySelector('#closeDiagram').addEventListener('click', closeRail);
  const togglePanel = () => panel.classList.toggle('collapsed');
  root.querySelector('#ws-panel-close').addEventListener('click', togglePanel);
  // a small floating button to reopen the session panel when collapsed
  const panelReopen = el('button', { class: 'ws-panel-reopen icon-btn', id: 'ws-panel-reopen', type: 'button', 'aria-label': 'Show session panel', html: '<svg width="16" height="16" viewBox="0 0 16 16" fill="none"><path d="M6 3l4 4-4 4" stroke="currentColor" stroke-width="1.4" stroke-linecap="round"/></svg>', style: 'display:none;position:absolute;left:8px;top:8px;z-index:20' });
  wsMain.style.position = 'relative';
  wsMain.appendChild(panelReopen);
  panelReopen.addEventListener('click', () => { panel.classList.remove('collapsed'); panelReopen.style.display = 'none'; });
  const panelObserver = new MutationObserver(() => {
    panelReopen.style.display = panel.classList.contains('collapsed') ? 'grid' : 'none';
  });
  panelObserver.observe(panel, { attributes: true, attributeFilter: ['class'] });

  // ---- session bootstrap --------------------------------------------------
  async function loadSession(id) {
    try {
      ws.completionDismissed = false;
      const res = await fetch(`${API}/sessions/${id}`);
      const data = await res.json();
      const sess = data.session || data;
      const session_title = sess.title || sess.goal || 'Untitled';
      ws.sessionGoal = sess.goal || '';
      ws.sessionTitle.textContent = ` - ${session_title}`;
      document.title = `Sage - ${session_title}`;
      ws.phaseBadge.textContent = phaseLabel(sess.phase);
      ws.phaseBadge.dataset.phase = sess.phase;
      const loaded_mode = sess.grounding_mode || 'grounded';
      ws.currentGrounding = loaded_mode;
      ws.modeBtn.dataset.mode = loaded_mode;
      ws.modeBtn.textContent = loaded_mode === 'strict' ? 'mode: strict' : 'mode: normal';
      ws.phaseBadge.dataset.grounding = loaded_mode;
      // re-render from scratch so history never duplicates.
      ws.box.innerHTML = '';
      ws.artifacts.length = 0;
      (data.messages || []).forEach((m) => {
        const content = m.role === 'assistant' ? stripAllQuestions(m.content, data.quiz) : m.content;
        const node = ws.core.addMessage(ws, m.role, content, m.role === 'assistant' ? { no_word_anim: true, instant: true } : { instant: true });
        // re-attach the turn's action chips from the persisted payload so a
        // reload keeps the Continue buttons instead of losing them.
        if (m.role === 'assistant' && Array.isArray(m.actions) && m.actions.length) {
          ws.core.appendActionChips(ws, node, m.actions);
        }
      });
      if (data.selected_files) {
        ws.currentSessionFiles = data.selected_files;
        ws.filesList.innerHTML = data.selected_files.map((f) =>
          `<div class="sidebar__item" data-file-id="${f.id}" role="button" tabindex="0" aria-label="file ${f.display_name}">` +
          `<span class="sidebar__item-dot ready"></span>` +
          `<span class="sidebar__item-text">${f.display_name}</span>` +
          `<span class="sidebar__item-meta">${f.num_chunks}</span></div>`).join('');
        renderFileTab(ws);
      } else {
        ws.currentSessionFiles = [];
        renderFileTab(ws);
      }
      if (data.plan) ws.planNodes.innerHTML = data.plan.map((n) => ws.core.planRowHtml(n, ws)).join('');
      // persist pending questions across a refresh: the server keeps unanswered
      // probe/check questions; re-render them so a reload shows the SAME ones.
      if (Array.isArray(data.quiz)) {
        const pending = data.quiz.filter((q) => q && q.status === 'pending');
        if (pending.length) {
          const byKind = {};
          pending.forEach((q) => { (byKind[q.kind] = byKind[q.kind] || []).push(q); });
          Object.keys(byKind).forEach((kind) => startProbeBatch(ws, byKind[kind], kind));
        }
        const done = data.quiz.filter((q) => q && q.status !== 'pending');
        if (done.length) renderAnsweredQuestions(ws, done);
      }
      loadSessionsList(ws);
      refreshChipsForPhase(ws);
      renderMasteryPanel(ws);
      updateCompletionState(ws);
      // auto-send the first message the home page carried over.
      const pending_message = sessionStorage.getItem('sage_pending_message');
      if (pending_message) {
        sessionStorage.removeItem('sage_pending_message');
        ws.input.value = pending_message;
        setTimeout(() => sendMessage(ws), 250);
      }
    } catch (e) {
      console.error('sage: failed to load session', e);
      ws.box.innerHTML = '<div class="file-viewer__empty">Could not load this session.</div>';
    }
  }

  // ---- composer wiring ----------------------------------------------------
  sendBtn.addEventListener('click', () => sendMessage(ws));
  input.addEventListener('keydown', (e) => {
    if (e.key === 'Enter' && !e.shiftKey && !e.isComposing) { e.preventDefault(); sendMessage(ws); }
  });
  input.addEventListener('input', () => {
    input.style.height = 'auto';
    input.style.height = `${Math.min(input.scrollHeight, 120)}px`;
  });
  stopBtn.addEventListener('click', () => {
    if (!ws.streamCtrl) return;
    ws.streamCtrl.abort();
    if (ws.sessionId) fetch(`${API}/sessions/${ws.sessionId}/stop`, { method: 'POST' }).catch(() => {});
  });
  modeBtn.addEventListener('click', () => toggleGroundingMode(ws));
  root.querySelector('#cta-continue').addEventListener('click', () => continueChatAfterLesson(ws));
  root.querySelector('#cta-review').addEventListener('click', () => reviewLessonSummary(ws));
  root.querySelector('#cta-new').addEventListener('click', startNewLesson);

  // clicking a session-file row opens the rail and previews it.
  ws.filesList.addEventListener('click', (e) => {
    const item = e.target.closest('[data-file-id]');
    if (!item) return;
    const fid = item.getAttribute('data-file-id');
    const file = ws.currentSessionFiles.find((f) => f.id === fid);
    if (file) { ws.selectedFileId = fid; renderFileTab(ws); loadFileContent(ws, file); openRail(); }
  });

  // ---- upload / attach modals --------------------------------------------
  const uploadModal = createUploadModal(ws);
  const attachModal = createAttachModal(ws);
  const fileInput = createFileInput();
  let pending_files = [];

  const fmtSize = (b) => (b < 1024 ? `${b} B` : b < 1048576 ? `${(b / 1024).toFixed(1)} KB` : `${(b / 1048576).toFixed(1)} MB`);
  const uploadList = uploadModal.querySelector('#upload-list');
  const uploadSubmit = uploadModal.querySelector('#upload-submit');
  const uploadStatus = uploadModal.querySelector('#upload-status');
  const uploadZone = uploadModal.querySelector('#upload-zone');

  function renderPending() {
    if (!pending_files.length) { uploadList.innerHTML = ''; uploadSubmit.disabled = true; return; }
    uploadList.innerHTML = pending_files.map((f, i) =>
      `<div class="upload_item"><span class="upload_item_name">${f.name}</span>` +
      `<span class="upload_item_size">${fmtSize(f.size)}</span>` +
      `<button class="upload_item_remove" type="button" data-idx="${i}" aria-label="Remove"><svg width="14" height="14" viewBox="0 0 14 14" fill="none"><path d="M4 4l6 6M10 4L4 10" stroke="currentColor" stroke-width="1.2" stroke-linecap="round"/></svg></button></div>`).join('');
    uploadSubmit.disabled = false;
  }
  function openUpload() {
    uploadModal.classList.add('open'); uploadModal.style.display = 'flex';
    uploadModal.setAttribute('aria-hidden', 'false');
    pending_files = []; renderPending(); uploadStatus.textContent = '';
  }
  function closeUpload() {
    uploadModal.classList.remove('open'); uploadModal.style.display = 'none';
    uploadModal.setAttribute('aria-hidden', 'true');
    pending_files = []; renderPending(); uploadStatus.textContent = ''; fileInput.value = '';
  }
  function addPending(files) {
    for (const f of files) if (!pending_files.find((p) => p.name === f.name && p.size === f.size)) pending_files.push(f);
    renderPending();
  }

  async function linkFilesToSession(uploaded) {
    const ids = (Array.isArray(uploaded) ? uploaded : []).map((f) => f && f.id).filter(Boolean);
    if (!ids.length) return;
    if (!ws.sessionId) { ws.core.setComposerError(ws, 'Create a session first.'); setTimeout(() => ws.core.clearComposerError(ws), 3000); return; }
    try {
      const r = await fetch(`${API}/sessions/${encodeURIComponent(ws.sessionId)}/files`, {
        method: 'POST', headers: { 'Content-Type': 'application/json' }, body: JSON.stringify({ file_ids: ids }),
      });
      if (!r.ok) { const err = await r.json().catch(() => ({})); throw new Error(err.detail || `Linking failed: ${r.status}`); }
      ws.core.showComposerToast(ws, `\u2713 ${ids.length} ${ids.length === 1 ? 'file' : 'files'} linked to this session.`);
    } catch (e) {
      ws.core.setComposerError(ws, e && e.message ? e.message : 'Could not link files to session.');
      setTimeout(() => ws.core.clearComposerError(ws), 3000);
    }
  }

  async function handleFilesDirect(files) {
    if (!files || !files.length) return;
    uploadStatus.textContent = '';
    const fd = new FormData();
    for (const f of files) fd.append('files', f);
    try {
      // the modal's own inline status line carries the upload feedback; no
      // chat status needed here since this is not a turn.
      uploadStatus.textContent = 'Uploading…';
      const r = await fetch(`${API}/files`, { method: 'POST', body: fd });
      if (!r.ok) { const err = await r.json().catch(() => ({})); throw new Error(err.detail || `Upload failed: ${r.status}`); }
      const uploaded = await r.json();
      uploadStatus.textContent = 'Upload complete';
      await linkFilesToSession(uploaded);
      if (ws.sessionId) loadSession(ws.sessionId);
      setTimeout(() => { uploadStatus.textContent = ''; }, 1500);
    } catch (e) {
      const msg = e && e.message ? e.message : 'Upload failed';
      ws.core.setComposerError(ws, msg);
      uploadStatus.textContent = msg;
      setTimeout(() => { ws.core.clearComposerError(ws); uploadStatus.textContent = ''; }, 3000);
    }
  }

  uploadSubmit.addEventListener('click', async () => {
    if (!pending_files.length) return;
    uploadSubmit.disabled = true; uploadSubmit.textContent = 'Uploading…';
    uploadStatus.textContent = 'Uploading…';
    const fd = new FormData();
    for (const f of pending_files) fd.append('files', f);
    try {
      const r = await fetch(`${API}/files`, { method: 'POST', body: fd });
      if (!r.ok) { const err = await r.json().catch(() => ({})); throw new Error(err.detail || `Upload failed: ${r.status}`); }
      const uploaded = await r.json();
      uploadStatus.textContent = 'Upload complete';
      await linkFilesToSession(uploaded);
      if (ws.sessionId) loadSession(ws.sessionId);
      setTimeout(() => { closeUpload(); }, 800);
    } catch (e) {
      const msg = e && e.message ? e.message : 'Upload failed';
      ws.core.setComposerError(ws, msg);
      uploadStatus.textContent = msg;
      uploadSubmit.disabled = false;
    } finally { uploadSubmit.textContent = 'Upload'; }
  });

  root.querySelector('#upload-btn').addEventListener('click', openUpload);
  uploadModal.querySelector('#upload-close').addEventListener('click', closeUpload);
  uploadModal.querySelector('#upload-cancel').addEventListener('click', closeUpload);
  uploadModal.querySelector('#upload-backdrop').addEventListener('click', closeUpload);
  uploadZone.addEventListener('click', () => fileInput.click());
  uploadZone.addEventListener('dragover', (e) => { e.preventDefault(); uploadZone.classList.add('dragover'); });
  uploadZone.addEventListener('dragleave', () => uploadZone.classList.remove('dragover'));
  uploadZone.addEventListener('drop', (e) => {
    e.preventDefault(); uploadZone.classList.remove('dragover');
    if (e.dataTransfer && e.dataTransfer.files && e.dataTransfer.files.length) addPending(e.dataTransfer.files);
  });
  uploadList.addEventListener('click', (e) => {
    const btn = e.target.closest('[data-idx]');
    if (btn) { const idx = parseInt(btn.getAttribute('data-idx'), 10); if (!isNaN(idx)) { pending_files.splice(idx, 1); renderPending(); } }
  });
  fileInput.addEventListener('change', (e) => {
    const files = e.target.files;
    if (!files || !files.length) return;
    const modal_open = uploadModal.classList.contains('open');
    if (modal_open) addPending(files); else handleFilesDirect(files);
    e.target.value = '';
  });

  // attach-from-library modal
  const attachList = attachModal.querySelector('#attach-library-list');
  const attachSubmit = attachModal.querySelector('#attach-submit');
  const attachStatus = attachModal.querySelector('#attach-status');
  let library_cache = [];
  async function loadLibrary() {
    try {
      const r = await fetch(`${API}/files`);
      if (!r.ok) return [];
      const arr = await r.json();
      library_cache = Array.isArray(arr) ? arr : [];
      return library_cache;
    } catch (_) { return []; }
  }
  function renderAttachList(selected_ids) {
    const current = new Set(ws.currentSessionFiles.map((f) => f.id));
    const ready = library_cache.filter((f) => f.status === 'ready' && !current.has(f.id));
    if (!ready.length) {
      attachList.innerHTML = '<div class="modal_hint" style="padding:var(--space-3);text-align:center">No other ready files in your library. Upload a new one below.</div>';
      return;
    }
    attachList.innerHTML = ready.map((f) => {
      const checked = selected_ids.has(f.id);
      return `<label class="attach_file_row"><input type="checkbox" value="${f.id}" ${checked ? 'checked' : ''}>` +
        `<span class="attach_file_name">${f.display_name || f.filename || f.name || f.id}</span>` +
        `<span class="attach_file_meta">${f.num_chunks != null ? f.num_chunks + ' chunks' : ''}</span></label>`;
    }).join('');
  }
  async function openAttach() {
    const cur = new Set(ws.currentSessionFiles.map((f) => f.id));
    await loadLibrary();
    renderAttachList(cur);
    attachModal.classList.add('open'); attachModal.style.display = 'flex';
    attachModal.setAttribute('aria-hidden', 'false');
    attachStatus.textContent = ''; attachSubmit.disabled = true;
  }
  function closeAttach() {
    attachModal.classList.remove('open'); attachModal.style.display = 'none';
    attachModal.setAttribute('aria-hidden', 'true');
  }
  attachList.addEventListener('change', () => {
    const checked = attachList.querySelectorAll('input[type=checkbox]:checked');
    attachSubmit.disabled = checked.length === 0;
  });
  attachSubmit.addEventListener('click', async () => {
    if (!ws.sessionId) return;
    const cur = new Set(ws.currentSessionFiles.map((f) => f.id));
    const chosen = Array.from(attachList.querySelectorAll('input[type=checkbox]:checked'))
      .map((c) => c.value).filter((id) => !cur.has(id));
    if (!chosen.length) return;
    attachSubmit.disabled = true; attachStatus.textContent = 'Attaching…';
    try {
      const r = await fetch(`${API}/sessions/${ws.sessionId}/files`, {
        method: 'POST', headers: { 'Content-Type': 'application/json' },
        body: JSON.stringify({ file_ids: [...cur, ...chosen] }),
      });
      if (!r.ok) throw new Error('attach failed');
      closeAttach();
      await loadSession(ws.sessionId);
      attachStatus.textContent = '';
      ws.core.showComposerToast(ws, `\u2713 ${chosen.length} file${chosen.length === 1 ? '' : 's'} attached.`);
    } catch (_) {
      attachStatus.textContent = 'Could not attach files. Try again.';
      attachSubmit.disabled = false;
    }
  });
  root.querySelector('#library-attach-btn').addEventListener('click', () => {
    if (ws.sessionId) openAttach(); else ws.core.setComposerError(ws, 'Select a session first to attach files.');
  });
  attachModal.querySelector('#attach-upload-btn').addEventListener('click', () => { closeAttach(); openUpload(); });
  attachModal.querySelector('#attach-close').addEventListener('click', closeAttach);
  attachModal.querySelector('#attach-cancel').addEventListener('click', closeAttach);
  attachModal.querySelector('#attach-backdrop').addEventListener('click', closeAttach);

  // drop files anywhere on the composer to upload.
  inputWrapper.addEventListener('dragover', (e) => { e.preventDefault(); inputWrapper.style.borderColor = 'var(--accent)'; });
  inputWrapper.addEventListener('dragleave', () => { inputWrapper.style.borderColor = ''; });
  inputWrapper.addEventListener('drop', (e) => {
    e.preventDefault(); inputWrapper.style.borderColor = '';
    if (e.dataTransfer && e.dataTransfer.files && e.dataTransfer.files.length) handleFilesDirect(e.dataTransfer.files);
  });

  // section collapse for the panel headers.
  panel.querySelectorAll('.sidebar__header').forEach((header) => {
    header.addEventListener('click', () => {
      const sec = header.closest('.sidebar__section');
      if (!sec) return;
      const open = sec.classList.toggle('open');
      header.setAttribute('aria-expanded', String(open));
    });
  });

  // esc closes modals + rail.
  const onKey = (e) => {
    if (e.key !== 'Escape') return;
    if (uploadModal.classList.contains('open')) closeUpload();
    else if (attachModal.classList.contains('open')) closeAttach();
    else if (!rail.classList.contains('closed')) closeRail();
  };
  document.addEventListener('keydown', onKey);

  // session rows in the panel open the session they name (click or enter).
  ws.sessionsList.addEventListener('click', (e) => {
    const item = e.target.closest('.sidebar__item[data-session-id]');
    if (!item) return;
    e.preventDefault();
    loadSession(item.dataset.sessionId);
  });
  ws.sessionsList.addEventListener('keydown', (e) => {
    if (e.key !== 'Enter' && e.key !== ' ') return;
    const item = e.target.closest('.sidebar__item[data-session-id]');
    if (!item) return;
    e.preventDefault();
    loadSession(item.dataset.sessionId);
  });

  // ---- boot ---------------------------------------------------------------
  if (sid) {
    loadSession(sid);
  } else {
    ws.box.innerHTML = '<div class="file-viewer__empty">No session selected. Pick one from the panel, or type a goal below to start a new lesson.</div>';
    loadSessionsList(ws);
  }

  // ---- teardown -----------------------------------------------------------
  return () => {
    try { ws.streamCtrl && ws.streamCtrl.abort(); } catch (_) { /* noop */ }
    (ws._probeWaiters || []).forEach((id) => clearInterval(id));
    document.removeEventListener('keydown', onKey);
    panelObserver.disconnect();
    uploadModal.remove(); attachModal.remove(); fileInput.remove();
  };
}
