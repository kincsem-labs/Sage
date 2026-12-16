/* sage spa sessions view: session cards, new-session modal, delete (single +
   bulk). ported from the old sage-sessions.html incl. the bulk toolbar, but
   every state change animates through the shared motion vocabulary: cards
   stagger in on load, a deleted card fades out before the list re-renders,
   and the modal rides the same rise/reverse as the workspace dialogs. */

import { api } from '../api.js';
import { el, fmtAgo, PHASE_LABELS, openModal, closeModal } from '../dom.js';
import { stagger, bindPress, press, exit } from '../motion.js';

// the old page's confirm() dialog, rebuilt as a shared modal so the exit
// animation is real and the flow never blocks on a native prompt.
function createConfirmModal() {
  const modal = el('div', { class: 'modal', id: 'confirm-modal', 'aria-hidden': 'true' }, [
    el('div', { class: 'modal_backdrop' }),
    el('div', { class: 'modal_dialog', role: 'dialog', 'aria-modal': 'true', 'aria-label': 'Confirm' }, [
      el('div', { class: 'modal_head' }, [
        el('div', { class: 'modal_title', id: 'confirm-title', text: 'Are you sure?' }),
      ]),
      el('p', { class: 'modal_hint', id: 'confirm-body', text: '' }),
      el('div', { class: 'modal_actions' }, [
        el('button', { class: 'btn btn_ghost', id: 'confirm-cancel', type: 'button', text: 'Cancel' }),
        el('button', { class: 'btn btn_danger', id: 'confirm-ok', type: 'button', text: 'Delete' }),
      ]),
    ]),
  ]);
  document.body.appendChild(modal);
  return modal;
}

function createNewSessionModal() {
  const modal = el('div', { class: 'modal', id: 'new-session-modal', 'aria-hidden': 'true' }, [
    el('div', { class: 'modal_backdrop' }),
    el('div', { class: 'modal_dialog', role: 'dialog', 'aria-modal': 'true', 'aria-label': 'New session' }, [
      el('div', { class: 'modal_head' }, [
        el('div', { class: 'modal_title', text: 'New Session' }),
        el('button', { class: 'icon-btn', id: 'ns-close', type: 'button', 'aria-label': 'Close', text: '\u2715' }),
      ]),
      el('div', { class: 'modal_field' }, [
        el('label', { class: 'modal_label', for: 'ns-goal', text: 'What do you want to learn?' }),
        el('textarea', { class: 'modal_input', id: 'ns-goal', rows: '3', placeholder: 'e.g. Understand Rolle\u2019s Theorem and its proofs' }),
      ]),
      el('div', { class: 'modal_field' }, [
        el('label', { class: 'modal_label', for: 'ns-mode', text: 'Grounding' }),
        el('select', { class: 'modal_select', id: 'ns-mode' }, [
          el('option', { value: 'grounded', text: 'Grounded \u2014 sources and general knowledge' }),
          el('option', { value: 'strict', text: 'Strict \u2014 only your files' }),
        ]),
      ]),
      el('div', { class: 'modal_actions' }, [
        el('button', { class: 'btn btn_ghost', id: 'ns-cancel', type: 'button', text: 'Cancel' }),
        el('button', { class: 'btn btn_primary', id: 'ns-submit', type: 'button', text: 'Create Session' }),
      ]),
    ]),
  ]);
  document.body.appendChild(modal);
  return modal;
}

export default function mount(root, ctx) {
  let alive = true;

  // ---- chrome ------------------------------------------------------------
  const newBtn = el('button', { class: 'btn btn_primary', id: 'new-session-btn', type: 'button', text: 'New Session' });
  const header = el('div', { class: 'page_header' }, [
    el('h1', { class: 'page_title', text: 'Sessions' }),
    newBtn,
  ]);
  const toolbar = el('div', { class: 'bulk_toolbar', id: 'bulk-toolbar', style: 'display:none;' }, [
    el('label', {}, [
      el('input', { class: 'session_checkbox', id: 'select-all', type: 'checkbox' }),
      'Select all',
    ]),
    el('span', { class: 'settings_status', id: 'bulk-count', text: '' }),
    el('button', { class: 'btn_bulk', id: 'delete-selected', type: 'button', disabled: true, text: 'Delete selected' }),
  ]);
  const list = el('div', { class: 'page_inner', id: 'session-list', style: 'gap:var(--space-3);' });
  const page = el('div', { class: 'page' }, [el('div', { class: 'page_inner' }, [header, toolbar, list])]);
  root.appendChild(page);

  const confirmModal = createConfirmModal();
  const newModal = createNewSessionModal();
  const confirmOk = confirmModal.querySelector('#confirm-ok');
  const confirmCancel = confirmModal.querySelector('#confirm-cancel');
  let confirmAction = null;

  function askConfirm(title, body, action) {
    confirmModal.querySelector('#confirm-title').textContent = title;
    confirmModal.querySelector('#confirm-body').textContent = body;
    confirmAction = action;
    openModal(confirmModal);
    confirmOk.focus();
  }
  confirmCancel.addEventListener('click', () => { confirmAction = null; closeModal(confirmModal); });
  confirmModal.querySelector('.modal_backdrop').addEventListener('click', () => { confirmAction = null; closeModal(confirmModal); });
  confirmOk.addEventListener('click', () => {
    const action = confirmAction;
    confirmAction = null;
    closeModal(confirmModal);
    if (action) action();
  });

  // ---- new session ---------------------------------------------------------
  const nsGoal = newModal.querySelector('#ns-goal');
  const nsMode = newModal.querySelector('#ns-mode');
  const nsSubmit = newModal.querySelector('#ns-submit');
  function openNew() {
    nsGoal.value = '';
    openModal(newModal);
    setTimeout(() => nsGoal.focus(), 60);
  }
  function closeNew() { closeModal(newModal); }
  newBtn.addEventListener('click', openNew);
  newModal.querySelector('#ns-close').addEventListener('click', closeNew);
  newModal.querySelector('#ns-cancel').addEventListener('click', closeNew);
  newModal.querySelector('.modal_backdrop').addEventListener('click', closeNew);

  async function createSession() {
    const goal = nsGoal.value.trim();
    if (!goal) { nsGoal.focus(); return; }
    nsSubmit.disabled = true;
    const orig = nsSubmit.textContent;
    nsSubmit.textContent = 'Creating\u2026';
    try {
      const data = await api.post('/sessions', { goal, grounding_mode: nsMode.value });
      const sid = data.id || (data.session && data.session.id);
      if (!sid) throw new Error('no session id returned');
      // same handoff as the home launchpad: the workspace auto-sends the goal.
      sessionStorage.setItem('sage_pending_message', goal);
      closeModal(newModal);
      ctx.navigate(`/workspace?session=${encodeURIComponent(sid)}`);
    } catch (e) {
      nsSubmit.textContent = 'Create failed. try again';
      setTimeout(() => { nsSubmit.textContent = orig; nsSubmit.disabled = false; }, 2500);
    } finally {
      if (alive) { nsSubmit.disabled = false; }
    }
  }
  nsSubmit.addEventListener('click', createSession);
  nsGoal.addEventListener('keydown', (e) => {
    if (e.key === 'Enter' && (e.metaKey || e.ctrlKey)) createSession();
  });

  // ---- selection ------------------------------------------------------------
  const selectAll = toolbar.querySelector('#select-all');
  const deleteSelected = toolbar.querySelector('#delete-selected');
  const bulkCount = toolbar.querySelector('#bulk-count');

  function selectedIds() {
    return Array.from(list.querySelectorAll('.session_checkbox:checked')).map((c) => c.dataset.id);
  }
  function syncToolbar() {
    const n = selectedIds().length;
    deleteSelected.disabled = n === 0;
    deleteSelected.textContent = n ? `Delete ${n} selected` : 'Delete selected';
    bulkCount.textContent = n ? `${n} selected` : '';
    const total = list.querySelectorAll('.session_checkbox').length;
    selectAll.checked = total > 0 && n === total;
  }

  // ---- delete ---------------------------------------------------------------
  async function deleteOne(id, cardEl) {
    const title = cardEl ? cardEl.querySelector('.session_card_title').textContent : 'this session';
    askConfirm('Delete session?', `\u201C${title}\u201D will be removed. This cannot be undone.`, async () => {
      try {
        await api.delete(`/sessions/${encodeURIComponent(id)}`);
        if (!alive) return;
        if (cardEl) {
          exit(cardEl, () => load()); // fade the card out, then re-render
        } else {
          load();
        }
      } catch (e) { /* the list stays as-is; a retry is one click away */ }
    });
  }

  async function bulkDelete() {
    const ids = selectedIds();
    if (!ids.length) return;
    askConfirm(
      `Delete ${ids.length} session${ids.length > 1 ? 's' : ''}?`,
      'This cannot be undone.',
      async () => {
        try {
          await api.post('/sessions/bulk-delete', { ids });
          if (alive) load();
        } catch (e) { /* leave the list intact */ }
      },
    );
  }
  deleteSelected.addEventListener('click', bulkDelete);
  selectAll.addEventListener('change', () => {
    list.querySelectorAll('.session_checkbox').forEach((c) => { c.checked = selectAll.checked; });
    syncToolbar();
  });

  // ---- list -----------------------------------------------------------------
  function sessionCard(s) {
    const phase = s.phase || 'setup';
    const label = PHASE_LABELS[phase] || phase;
    const grounding = s.grounding_mode === 'strict'
      ? 'Strict grounding: only your files'
      : 'Grounded: sources and general knowledge';
    const fileCount = Array.isArray(s.file_ids) ? s.file_ids.length : 0;
    return el('div', {
      class: 'session_card',
      tabindex: '0',
      role: 'link',
      'aria-label': s.title || s.goal || 'Untitled',
      dataset: { session: s.id },
    }, [
      el('div', { class: 'session_card_head' }, [
        el('input', { class: 'session_checkbox', type: 'checkbox', 'aria-label': 'Select session', dataset: { id: s.id } }),
        el('div', { class: 'session_card_title', text: s.title || s.goal || 'Untitled' }),
        el('span', { class: 'session_card_phase', dataset: { phase }, text: label }),
      ]),
      el('div', { class: 'session_card_desc', text: s.goal && s.goal !== s.title ? s.goal : grounding }),
      el('div', { class: 'session_card_meta' }, [
        el('span', { text: `${fileCount} file${fileCount === 1 ? '' : 's'}` }),
        el('span', { text: `updated ${fmtAgo(s.updated_at)}` }),
        el('span', { text: s.grounding_mode === 'strict' ? 'strict' : 'grounded' }),
      ]),
      el('div', { class: 'session_card_actions' }, [
        el('button', { class: 'btn_small danger', type: 'button', text: 'Delete', dataset: { del: s.id } }),
      ]),
    ]);
  }

  async function load() {
    if (!alive) return;
    list.innerHTML = '<div class="loading_note">Loading sessions\u2026</div>';
    let data;
    try {
      data = await api.get('/sessions');
    } catch (e) {
      if (!alive) return;
      list.innerHTML = '';
      list.appendChild(el('div', { class: 'empty_state', text: 'Could not load sessions. Is the server running?' }));
      return;
    }
    if (!alive) return;
    list.innerHTML = '';
    if (!data.length) {
      toolbar.style.display = 'none';
      list.appendChild(el('div', { class: 'empty_state' }, [
        el('div', { style: 'font-size:15px;color:var(--muted);margin-bottom:6px;', text: 'No sessions yet.' }),
        el('div', { text: 'Start one from the home page or the New Session button.' }),
      ]));
      return;
    }
    toolbar.style.display = '';
    const cards = data.map(sessionCard);
    cards.forEach((c) => list.appendChild(c));
    stagger(cards, { step: 45 });
    syncToolbar();
  }

  list.addEventListener('click', (e) => {
    const del = e.target.closest('[data-del]');
    if (del) {
      e.stopPropagation();
      const card = del.closest('.session_card');
      deleteOne(del.dataset.del, card);
      return;
    }
    if (e.target.classList.contains('session_checkbox')) { syncToolbar(); return; }
    const card = e.target.closest('.session_card');
    if (card) ctx.navigate(`/workspace?session=${encodeURIComponent(card.dataset.session)}`);
  });
  list.addEventListener('keydown', (e) => {
    if (e.key !== 'Enter' && e.key !== ' ') return;
    const card = e.target.closest('.session_card');
    if (card && e.target === card) {
      e.preventDefault();
      ctx.navigate(`/workspace?session=${encodeURIComponent(card.dataset.session)}`);
    }
  });

  // global escape closes whichever modal is open.
  const onKey = (e) => {
    if (e.key !== 'Escape') return;
    if (confirmModal.classList.contains('open')) { confirmAction = null; closeModal(confirmModal); }
    else if (newModal.classList.contains('open')) closeNew();
  };
  document.addEventListener('keydown', onKey);

  press(newBtn);
  bindPress(page);
  load();

  return () => {
    alive = false;
    document.removeEventListener('keydown', onKey);
    confirmModal.remove();
    newModal.remove();
  };
}