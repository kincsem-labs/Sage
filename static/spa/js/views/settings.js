/* sage spa settings view: teaching preferences, model & context, updates,
   mastery reset. ported from the old sage-settings.html (all four sections),
   rebuilt on the shared motion vocabulary: sections stagger in on load, save
   buttons give inline feedback, and the mastery reset rides a real animated
   confirm dialog instead of the native confirm(). */

import { api } from '../api.js';
import { el, openModal, closeModal } from '../dom.js';
import { stagger, bindPress, press } from '../motion.js';

// ---- confirm modal (shared shape with sessions/library) ---------------------
function createConfirmModal() {
  const modal = el('div', { class: 'modal', id: 'set-confirm-modal', 'aria-hidden': 'true' }, [
    el('div', { class: 'modal_backdrop' }),
    el('div', { class: 'modal_dialog', role: 'dialog', 'aria-modal': 'true', 'aria-label': 'Confirm' }, [
      el('div', { class: 'modal_head' }, [
        el('div', { class: 'modal_title', id: 'set-confirm-title', text: 'Are you sure?' }),
      ]),
      el('p', { class: 'modal_hint', id: 'set-confirm-body', text: '' }),
      el('div', { class: 'modal_actions' }, [
        el('button', { class: 'btn btn_ghost', id: 'set-confirm-cancel', type: 'button', text: 'Cancel' }),
        el('button', { class: 'btn btn_danger', id: 'set-confirm-ok', type: 'button', text: 'Reset' }),
      ]),
    ]),
  ]);
  document.body.appendChild(modal);
  return modal;
}

// ---- field builders -----------------------------------------------------------
function selectField(id, label, help, options) {
  const sel = el('select', { class: 'field_select', id });
  for (const [value, text] of options) sel.appendChild(el('option', { value, text }));
  return el('div', { class: 'field' }, [
    el('label', { class: 'field_label', for: id, text: label }),
    sel,
    el('div', { class: 'field_help', text: help }),
  ]);
}

function section(title, desc, children) {
  return el('div', { class: 'settings_section' }, [
    el('div', { class: 'settings_section_title', text: title }),
    desc ? el('div', { class: 'settings_section_desc', text: desc }) : null,
    ...children,
  ].filter(Boolean));
}

// ---- view ---------------------------------------------------------------------
export default function mount(root, ctx) {
  let alive = true;

  const confirmModal = createConfirmModal();
  let confirmAction = null;
  function askConfirm(title, bodyText, action) {
    confirmModal.querySelector('#set-confirm-title').textContent = title;
    confirmModal.querySelector('#set-confirm-body').textContent = bodyText;
    confirmAction = action;
    openModal(confirmModal);
    confirmModal.querySelector('#set-confirm-cancel').focus();
  }
  function closeConfirm() { confirmAction = null; closeModal(confirmModal); }
  confirmModal.querySelector('#set-confirm-cancel').addEventListener('click', closeConfirm);
  confirmModal.querySelector('.modal_backdrop').addEventListener('click', closeConfirm);
  confirmModal.querySelector('#set-confirm-ok').addEventListener('click', () => {
    const action = confirmAction;
    closeConfirm();
    if (action) action();
  });

  // ---- teaching preferences ------------------------------------------------------
  const prefDepth = selectField('pref-depth', 'Depth', 'How detailed should explanations be? Standard covers key ideas with enough context to follow.', [
    ['brief', 'Brief — concise explanations'],
    ['standard', 'Standard — balanced detail'],
    ['deep', 'Deep — thorough explanations'],
  ]);
  const prefPacing = selectField('pref-pacing', 'Pacing', "How quickly does Sage introduce new concepts? Normal assumes basic familiarity with prerequisites.", [
    ['slow', 'Slow — more repetition and practice'],
    ['normal', 'Normal — standard progression'],
    ['fast', "Fast — skip ahead when you're confident"],
  ]);
  const prefStyle = selectField('pref-style', 'Teaching Style', 'Analogy-first leads with intuitive comparisons before formal definitions.', [
    ['analogy-first', 'Analogy-first — start with intuitive examples'],
    ['examples-first', 'Examples-first — concrete examples first'],
    ['formal-first', 'Formal-first — definitions and theorems first'],
  ]);
  const prefNotes = el('div', { class: 'field' }, [
    el('label', { class: 'field_label', for: 'pref-notes', text: 'Additional Notes' }),
    el('textarea', { class: 'field_textarea', id: 'pref-notes', rows: '3', placeholder: 'Anything else Sage should know about how you learn best…' }),
    el('div', { class: 'field_help', text: 'Optional notes that Sage will consider when generating responses.' }),
  ]);
  const savePrefsBtn = el('button', { class: 'btn btn_primary', id: 'save-prefs', type: 'button', text: 'Save Preferences' });
  const prefSection = section('Teaching Preferences', 'Control how Sage teaches — depth, pacing, and style of explanations.', [
    prefDepth, prefPacing, prefStyle, prefNotes,
    el('div', { class: 'settings_row' }, [savePrefsBtn]),
  ]);

  async function loadPrefs() {
    try {
      const d = await api.get('/preferences');
      if (!alive) return;
      prefDepth.querySelector('select').value = d.depth || 'standard';
      prefPacing.querySelector('select').value = d.pacing || 'normal';
      prefStyle.querySelector('select').value = d.style || 'analogy-first';
      prefNotes.querySelector('textarea').value = d.notes || '';
    } catch (e) { /* defaults stay */ }
  }

  savePrefsBtn.addEventListener('click', async () => {
    const body = {
      depth: prefDepth.querySelector('select').value,
      pacing: prefPacing.querySelector('select').value,
      style: prefStyle.querySelector('select').value,
      notes: prefNotes.querySelector('textarea').value,
    };
    const orig = savePrefsBtn.textContent;
    savePrefsBtn.disabled = true;
    savePrefsBtn.textContent = 'Saving…';
    try {
      await api.patch('/preferences', body);
      if (!alive) return;
      savePrefsBtn.textContent = 'Saved ✓';
      setTimeout(() => { if (alive) { savePrefsBtn.textContent = orig; savePrefsBtn.disabled = false; } }, 1500);
    } catch (e) {
      if (!alive) return;
      savePrefsBtn.textContent = 'Save failed. try again';
      setTimeout(() => { if (alive) { savePrefsBtn.textContent = orig; savePrefsBtn.disabled = false; } }, 2500);
    }
  });

  // ---- model & context --------------------------------------------------------------
  const modelInput = el('input', { class: 'field_input', id: 'model-input', type: 'text', placeholder: 'e.g. llama3.1:8b or qwen2.5:32b' });
  const contextSelect = selectField('context-select', 'Context Window', 'How much conversation history the model can see at once.', [
    ['4096', '4096 tokens'],
    ['8192', '8192 tokens'],
    ['16384', '16384 tokens'],
    ['32768', '32768 tokens'],
  ]);
  const liteToggle = selectField('lite-toggle', 'Prompt Mode', 'Lite trims the system prompt for smaller models; Full uses the complete teaching prompt.', [
    ['light', 'Lite — for smaller models'],
    ['full', 'Full — for larger or cloud models'],
  ]);
  const thinkingToggle = selectField('thinking-toggle', 'Extended Thinking', 'Lets reasoning-capable models show their work before answering.', [
    ['on', 'On'],
    ['off', 'Off'],
  ]);
  const modelStatus = el('div', { class: 'settings_status', id: 'model-status', text: '' });
  const saveModelBtn = el('button', { class: 'btn btn_primary', id: 'save-model', type: 'button', text: 'Save Model Settings' });
  const modelSection = section('Model & Context', 'Which model Sage uses and how it is prompted. Changes apply to new turns.', [
    el('div', { class: 'field' }, [
      el('label', { class: 'field_label', for: 'model-input', text: 'Model' }),
      modelInput,
    ]),
    contextSelect, liteToggle, thinkingToggle,
    el('div', { class: 'settings_row' }, [saveModelBtn, modelStatus]),
  ]);

  function describe(d) {
    return `Active: ${d.model || '—'} · ${d.num_ctx} tokens · ${d.lightweight ? 'Lite' : 'Full'} · thinking ${d.thinking ? 'on' : 'off'}`;
  }

  async function loadModelConfig() {
    try {
      const d = await api.get('/model-config');
      if (!alive) return;
      if (d.model) modelInput.value = d.model;
      const ctxSel = contextSelect.querySelector('select');
      if (d.num_ctx && Array.from(ctxSel.options).some((o) => o.value === String(d.num_ctx))) {
        ctxSel.value = String(d.num_ctx);
      }
      liteToggle.querySelector('select').value = d.lightweight ? 'light' : 'full';
      thinkingToggle.querySelector('select').value = d.thinking ? 'on' : 'off';
      modelStatus.textContent = describe(d);
    } catch (e) { modelStatus.textContent = 'Could not load model settings.'; }
  }

  saveModelBtn.addEventListener('click', async () => {
    const model = modelInput.value.trim();
    if (!model) { modelInput.focus(); return; }
    const payload = {
      model,
      num_ctx: Number(contextSelect.querySelector('select').value || 16384),
      lightweight: liteToggle.querySelector('select').value === 'light',
      thinking: thinkingToggle.querySelector('select').value === 'on',
    };
    const orig = saveModelBtn.textContent;
    saveModelBtn.disabled = true;
    saveModelBtn.textContent = 'Saving…';
    try {
      const d = await api.patch('/model-config', payload);
      if (!alive) return;
      modelStatus.textContent = `Saved · ${describe(d)}`;
      saveModelBtn.textContent = 'Saved ✓';
      setTimeout(() => { if (alive) { saveModelBtn.textContent = orig; saveModelBtn.disabled = false; } }, 1500);
    } catch (e) {
      if (!alive) return;
      modelStatus.textContent = 'Save failed.';
      saveModelBtn.textContent = 'Save failed. try again';
      setTimeout(() => { if (alive) { saveModelBtn.textContent = orig; saveModelBtn.disabled = false; } }, 2500);
    }
  });

  // ---- updates ------------------------------------------------------------------------
  const updateStatus = el('div', { class: 'settings_status', id: 'update-status', text: '' });
  const checkUpdatesBtn = el('button', { class: 'btn btn_ghost', id: 'check-updates', type: 'button', text: 'Check for Updates' });
  const updateSection = section('Updates', 'Pull the latest Sage code from the repo and restart the server.', [
    el('div', { class: 'settings_row' }, [checkUpdatesBtn, updateStatus]),
  ]);

  checkUpdatesBtn.addEventListener('click', async () => {
    const orig = checkUpdatesBtn.textContent;
    checkUpdatesBtn.disabled = true;
    checkUpdatesBtn.textContent = 'Checking…';
    updateStatus.textContent = '';
    try {
      const body = await api.post('/update');
      if (!alive) return;
      updateStatus.textContent = body.message || 'Done.';
      checkUpdatesBtn.textContent = body.updated ? 'Updated' : 'Up to date';
      setTimeout(() => {
        if (!alive) return;
        checkUpdatesBtn.textContent = orig;
        checkUpdatesBtn.disabled = false;
        if (body.updated) window.location.reload();
      }, body.updated ? 3000 : 2000);
    } catch (e) {
      if (!alive) return;
      updateStatus.textContent = e.message || 'Update failed.';
      checkUpdatesBtn.textContent = 'Update failed';
      setTimeout(() => { if (alive) { checkUpdatesBtn.textContent = orig; checkUpdatesBtn.disabled = false; } }, 2500);
    }
  });

  // ---- mastery ----------------------------------------------------------------------------
  const resetMasteryBtn = el('button', { class: 'btn btn_danger', id: 'reset-mastery', type: 'button', text: 'Reset Mastery Data' });
  const masterySection = section('Mastery', 'Manage your learning progress and concept mastery data.', [
    el('div', { class: 'settings_row' }, [resetMasteryBtn]),
    el('div', { class: 'field_help', text: 'This will clear all concept mastery scores and learning history. This cannot be undone.' }),
  ]);

  resetMasteryBtn.addEventListener('click', () => {
    askConfirm('Reset mastery data?', 'All concept mastery scores and learning history will be cleared. This cannot be undone.', async () => {
      const orig = resetMasteryBtn.textContent;
      resetMasteryBtn.disabled = true;
      resetMasteryBtn.textContent = 'Resetting…';
      try {
        await api.delete('/mastery');
        if (!alive) return;
        resetMasteryBtn.textContent = 'Reset ✓';
        setTimeout(() => { if (alive) { resetMasteryBtn.textContent = orig; resetMasteryBtn.disabled = false; } }, 1800);
      } catch (e) {
        if (!alive) return;
        resetMasteryBtn.textContent = 'Reset failed. try again';
        setTimeout(() => { if (alive) { resetMasteryBtn.textContent = orig; resetMasteryBtn.disabled = false; } }, 2500);
      }
    });
  });

  // ---- assemble ------------------------------------------------------------------------------
  const header = el('div', { class: 'page_header' }, [
    el('h1', { class: 'page_title', text: 'Settings' }),
  ]);
  const body = el('div', { class: 'page_inner', style: 'gap:var(--space-5);' }, [
    prefSection, modelSection, updateSection, masterySection,
  ]);
  const page = el('div', { class: 'page' }, [el('div', { class: 'page_inner' }, [header, body])]);
  root.appendChild(page);

  const onKey = (e) => { if (e.key === 'Escape' && confirmModal.classList.contains('open')) closeConfirm(); };
  document.addEventListener('keydown', onKey);

  press(savePrefsBtn);
  press(saveModelBtn);
  press(checkUpdatesBtn);
  press(resetMasteryBtn);
  bindPress(page);
  stagger(body.children, { step: 55 });
  loadPrefs();
  loadModelConfig();

  return () => {
    alive = false;
    document.removeEventListener('keydown', onKey);
    confirmModal.remove();
  };
}