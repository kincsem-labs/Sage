/* sage spa library view: file table + upload modal + excerpt viewer + retry/
   delete. ported from the old sage-library.html, rebuilt on the shared motion
   vocabulary: rows stagger in on load, a deleted row fades out before the list
   re-renders, the upload and excerpt dialogs ride the same rise/reverse as the
   workspace modals. the excerpt viewer pages through the whole document via
   the chunk-less /excerpts listing instead of the old type-a-chunk-id form. */

import { api } from '../api.js';
import { el, fmtBytes, openModal, closeModal } from '../dom.js';
import { stagger, bindPress, press, exit } from '../motion.js';

// ---- modals ----------------------------------------------------------------

function createConfirmModal() {
  const modal = el('div', { class: 'modal', id: 'lib-confirm-modal', 'aria-hidden': 'true' }, [
    el('div', { class: 'modal_backdrop' }),
    el('div', { class: 'modal_dialog', role: 'dialog', 'aria-modal': 'true', 'aria-label': 'Confirm' }, [
      el('div', { class: 'modal_head' }, [
        el('div', { class: 'modal_title', id: 'lib-confirm-title', text: 'Are you sure?' }),
      ]),
      el('p', { class: 'modal_hint', id: 'lib-confirm-body', text: '' }),
      el('div', { class: 'modal_actions' }, [
        el('button', { class: 'btn btn_ghost', id: 'lib-confirm-cancel', type: 'button', text: 'Cancel' }),
        el('button', { class: 'btn btn_danger', id: 'lib-confirm-ok', type: 'button', text: 'Delete' }),
      ]),
    ]),
  ]);
  document.body.appendChild(modal);
  return modal;
}

function createUploadModal() {
  const modal = el('div', { class: 'modal', id: 'lib-upload-modal', 'aria-hidden': 'true' }, [
    el('div', { class: 'modal_backdrop' }),
    el('div', { class: 'modal_dialog', role: 'dialog', 'aria-modal': 'true', 'aria-label': 'Upload files' }, [
      el('div', { class: 'modal_head' }, [
        el('div', { class: 'modal_title', text: 'Upload files' }),
        el('button', { class: 'icon-btn', id: 'lib-upload-close', type: 'button', 'aria-label': 'Close', text: '\u2715' }),
      ]),
      el('p', { class: 'modal_hint', text: 'PDF, DOCX, PPTX, MD, TEX, TXT. Drag and drop or click to select. Multiple files allowed.' }),
      el('div', { class: 'upload_zone', id: 'lib-upload-zone', role: 'button', tabindex: '0', 'aria-label': 'Upload drop zone' }, [
        el('div', { class: 'upload_zone_title', text: 'Drag and drop files here' }),
        el('div', { class: 'upload_zone_hint', text: 'or click to browse' }),
      ]),
      el('input', { type: 'file', id: 'lib-file-input', multiple: true, accept: '.pdf,.docx,.pptx,.md,.tex,.txt,.TXT,.PDF,.MD', style: 'display:none;' }),
      el('div', { class: 'upload_list', id: 'lib-upload-list', 'aria-live': 'polite' }),
      el('div', { class: 'modal_actions' }, [
        el('button', { class: 'btn btn_ghost', id: 'lib-upload-cancel', type: 'button', text: 'Cancel' }),
        el('button', { class: 'btn btn_primary', id: 'lib-upload-submit', type: 'button', disabled: true, text: 'Upload' }),
      ]),
      el('div', { class: 'modal_hint', id: 'lib-upload-status', 'aria-live': 'polite' }),
    ]),
  ]);
  document.body.appendChild(modal);
  return modal;
}

function createExcerptModal() {
  const modal = el('div', { class: 'modal', id: 'lib-excerpt-modal', 'aria-hidden': 'true' }, [
    el('div', { class: 'modal_backdrop' }),
    el('div', { class: 'modal_dialog', role: 'dialog', 'aria-modal': 'true', 'aria-label': 'Excerpts', style: 'max-width:680px;' }, [
      el('div', { class: 'modal_head' }, [
        el('div', { class: 'modal_title', id: 'lib-excerpt-title', text: 'Excerpts' }),
        el('button', { class: 'icon-btn', id: 'lib-excerpt-close', type: 'button', 'aria-label': 'Close', text: '\u2715' }),
      ]),
      el('div', { class: 'excerpt_list', id: 'lib-excerpt-body', 'aria-live': 'polite' }, [
        el('div', { class: 'loading_note', text: 'Loading chunks\u2026' }),
      ]),
    ]),
  ]);
  document.body.appendChild(modal);
  return modal;
}

// ---- helpers -----------------------------------------------------------------

function statusClass(s) {
  if (s === 'ready') return 'ready';
  if (s === 'failed' || s === 'error') return 'error';
  return 'pending';
}

function pill(cls, label) {
  return el('span', { class: `status_pill ${cls}` }, [
    el('span', { class: 'dot' }),
    label,
  ]);
}

// ---- view --------------------------------------------------------------------

export default function mount(root, ctx) {
  let alive = true;
  let filesCache = [];

  // ---- chrome ---------------------------------------------------------------
  const uploadBtn = el('button', { class: 'btn btn_primary', id: 'upload-btn', type: 'button', text: 'Upload Files' });
  const header = el('div', { class: 'page_header' }, [
    el('h1', { class: 'page_title', text: 'Library' }),
    uploadBtn,
  ]);
  const body = el('div', { class: 'page_inner', id: 'file-body' }, [
    el('div', { class: 'loading_note', text: 'Loading files\u2026' }),
  ]);
  const page = el('div', { class: 'page' }, [el('div', { class: 'page_inner' }, [header, body])]);
  root.appendChild(page);

  const confirmModal = createConfirmModal();
  const uploadModal = createUploadModal();
  const excerptModal = createExcerptModal();
  let confirmAction = null;

  function askConfirm(title, bodyText, action) {
    confirmModal.querySelector('#lib-confirm-title').textContent = title;
    confirmModal.querySelector('#lib-confirm-body').textContent = bodyText;
    confirmAction = action;
    openModal(confirmModal);
    confirmModal.querySelector('#lib-confirm-ok').focus();
  }
  confirmModal.querySelector('#lib-confirm-cancel').addEventListener('click', () => { confirmAction = null; closeModal(confirmModal); });
  confirmModal.querySelector('.modal_backdrop').addEventListener('click', () => { confirmAction = null; closeModal(confirmModal); });
  confirmModal.querySelector('#lib-confirm-ok').addEventListener('click', () => {
    const action = confirmAction;
    confirmAction = null;
    closeModal(confirmModal);
    if (action) action();
  });

  // ---- upload -------------------------------------------------------------------
  const fileInput = uploadModal.querySelector('#lib-file-input');
  const uploadZone = uploadModal.querySelector('#lib-upload-zone');
  const uploadList = uploadModal.querySelector('#lib-upload-list');
  const uploadSubmit = uploadModal.querySelector('#lib-upload-submit');
  const uploadStatus = uploadModal.querySelector('#lib-upload-status');
  let pendingFiles = [];

  function renderPending() {
    uploadList.innerHTML = '';
    if (!pendingFiles.length) { uploadSubmit.disabled = true; return; }
    pendingFiles.forEach((f, i) => {
      uploadList.appendChild(el('div', { class: 'upload_item' }, [
        el('span', { class: 'upload_item_name', text: f.name }),
        el('span', { class: 'upload_item_size', text: fmtBytes(f.size) }),
        el('button', {
          class: 'upload_item_remove', type: 'button', 'aria-label': 'Remove', dataset: { idx: String(i) },
          text: '\u2715',
        }),
      ]));
    });
    uploadSubmit.disabled = false;
  }

  function addFiles(fileList) {
    for (const f of fileList) pendingFiles.push(f);
    renderPending();
  }

  function openUpload() {
    pendingFiles = [];
    renderPending();
    uploadStatus.textContent = '';
    uploadSubmit.textContent = 'Upload';
    uploadSubmit.disabled = true;
    openModal(uploadModal);
  }
  function closeUpload() { closeModal(uploadModal); }

  uploadBtn.addEventListener('click', openUpload);
  uploadModal.querySelector('#lib-upload-close').addEventListener('click', closeUpload);
  uploadModal.querySelector('#lib-upload-cancel').addEventListener('click', closeUpload);
  uploadModal.querySelector('.modal_backdrop').addEventListener('click', closeUpload);

  uploadZone.addEventListener('click', () => fileInput.click());
  uploadZone.addEventListener('keydown', (e) => {
    if (e.key === 'Enter' || e.key === ' ') { e.preventDefault(); fileInput.click(); }
  });
  uploadZone.addEventListener('dragover', (e) => { e.preventDefault(); uploadZone.classList.add('dragover'); });
  uploadZone.addEventListener('dragleave', () => uploadZone.classList.remove('dragover'));
  uploadZone.addEventListener('drop', (e) => {
    e.preventDefault();
    uploadZone.classList.remove('dragover');
    if (e.dataTransfer.files.length) addFiles(e.dataTransfer.files);
  });
  fileInput.addEventListener('change', () => {
    if (fileInput.files.length) addFiles(fileInput.files);
    fileInput.value = '';
  });
  uploadList.addEventListener('click', (e) => {
    const rm = e.target.closest('[data-idx]');
    if (rm) { pendingFiles.splice(Number(rm.dataset.idx), 1); renderPending(); }
  });

  async function doUpload() {
    if (!pendingFiles.length) return;
    uploadSubmit.disabled = true;
    const orig = uploadSubmit.textContent;
    uploadSubmit.textContent = 'Uploading\u2026';
    uploadStatus.textContent = '';
    const fd = new FormData();
    for (const f of pendingFiles) fd.append('files', f);
    try {
      await api.upload('/files', fd);
      pendingFiles = [];
      renderPending();
      closeUpload();
      load();
    } catch (e) {
      uploadStatus.textContent = e.message || 'Upload failed.';
      uploadSubmit.textContent = 'Retry upload';
      uploadSubmit.disabled = false;
    } finally {
      if (alive && uploadSubmit.textContent === 'Uploading\u2026') {
        uploadSubmit.textContent = orig;
        uploadSubmit.disabled = false;
      }
    }
  }
  uploadSubmit.addEventListener('click', doUpload);

  // ---- excerpts -----------------------------------------------------------------
  async function openExcerpts(fileId) {
    const rec = filesCache.find((f) => f.id === fileId);
    excerptModal.querySelector('#lib-excerpt-title').textContent =
      `Excerpts \u2014 ${rec ? rec.display_name : 'file'}`;
    const box = excerptModal.querySelector('#lib-excerpt-body');
    box.innerHTML = '<div class="loading_note">Loading chunks\u2026</div>';
    openModal(excerptModal);
    try {
      const data = await api.get(`/files/${encodeURIComponent(fileId)}/excerpts`);
      if (!alive) return;
      box.innerHTML = '';
      const items = data.excerpts || [];
      if (!items.length) {
        box.appendChild(el('div', { class: 'modal_hint', text: 'No chunks found for this file.' }));
        return;
      }
      items.forEach((c) => {
        box.appendChild(el('div', { class: 'excerpt_chunk' }, [
          el('div', { class: 'excerpt_location', text: c.location || `chunk ${c.chunk_index}` }),
          el('div', { class: 'excerpt_text', text: c.text }),
        ]));
      });
      stagger(box.children, { step: 30, small: true });
    } catch (e) {
      if (!alive) return;
      box.innerHTML = '';
      box.appendChild(el('div', { class: 'modal_error', text: e.message || 'Could not load excerpts.' }));
    }
  }
  excerptModal.querySelector('#lib-excerpt-close').addEventListener('click', () => closeModal(excerptModal));
  excerptModal.querySelector('.modal_backdrop').addEventListener('click', () => closeModal(excerptModal));

  // ---- delete / retry ------------------------------------------------------------
  async function deleteFile(id, rowEl) {
    const rec = filesCache.find((f) => f.id === id);
    askConfirm('Delete file?', `\u201C${rec ? rec.display_name : 'this file'}\u201D and all its chunks will be removed. This cannot be undone.`, async () => {
      try {
        await api.delete(`/files/${encodeURIComponent(id)}`);
        if (!alive) return;
        if (rowEl) exit(rowEl, () => load());
        else load();
      } catch (e) { /* keep the list as-is */ }
    });
  }

  async function retryFile(id) {
    try {
      await api.post(`/files/${encodeURIComponent(id)}/retry`);
      load();
    } catch (e) { /* keep the list as-is */ }
  }

  // ---- list ------------------------------------------------------------------------
  function fileRow(f) {
    const cls = statusClass(f.status);
    const tr = el('tr', { class: cls === 'ready' ? 'row_ready' : '', dataset: { open: cls === 'ready' ? f.id : '' } });
    const nameCell = el('td', {}, [el('div', { class: 'file_name', text: f.display_name })]);
    if (cls === 'error' && f.error) nameCell.appendChild(el('div', { class: 'file_error', text: f.error }));
    if (f.paired_file_id) {
      const partner = filesCache.find((x) => x.id === f.paired_file_id);
      if (partner) nameCell.appendChild(el('div', { class: 'file_meta', text: `paired with ${partner.display_name}` }));
    }
    if (f.subject) nameCell.appendChild(el('div', { class: 'file_meta', text: `subject: ${f.subject}` }));
    tr.appendChild(nameCell);
    tr.appendChild(el('td', { class: 'file_size', text: fmtBytes(f.size_bytes) }));
    tr.appendChild(el('td', { class: 'file_chunks', text: f.num_chunks ? String(f.num_chunks) : '\u2014' }));
    tr.appendChild(el('td', {}, [pill(cls, f.status)]));
    const actions = el('td', {}, [
      el('div', { class: 'actions' }, [
        cls === 'error'
          ? el('button', { class: 'btn_small', type: 'button', text: 'retry', dataset: { retry: f.id } })
          : null,
        el('button', { class: 'btn_small danger', type: 'button', text: 'delete', dataset: { del: f.id } }),
      ]),
    ]);
    tr.appendChild(actions);
    return tr;
  }

  async function load() {
    if (!alive) return;
    body.innerHTML = '<div class="loading_note">Loading files\u2026</div>';
    let data;
    try {
      data = await api.get('/files');
    } catch (e) {
      if (!alive) return;
      body.innerHTML = '';
      body.appendChild(el('div', { class: 'empty_state', text: 'Could not load files. Is the server running?' }));
      return;
    }
    if (!alive) return;
    filesCache = data;
    body.innerHTML = '';
    if (!data.length) {
      body.appendChild(el('div', { class: 'empty_state' }, [
        el('div', { style: 'font-size:15px;color:var(--muted);margin-bottom:6px;', text: 'No files yet.' }),
        el('div', { text: 'Upload PDFs, notes, or LaTeX to ground your sessions.' }),
      ]));
      return;
    }
    const wrap = el('div', { class: 'file_table_wrap' });
    const table = el('table', { class: 'file_table' }, [
      el('thead', {}, [
        el('tr', {}, [
          el('th', { text: 'Name' }),
          el('th', { text: 'Size' }),
          el('th', { text: 'Chunks' }),
          el('th', { text: 'Status' }),
          el('th', { style: 'text-align:right;', text: 'Actions' }),
        ]),
      ]),
      el('tbody', { id: 'file-tbody' }),
    ]);
    const tbody = table.querySelector('#file-tbody');
    const rows = data.map(fileRow);
    rows.forEach((r) => tbody.appendChild(r));
    wrap.appendChild(table);
    body.appendChild(wrap);
    stagger(rows, { step: 35, small: true });
  }

  body.addEventListener('click', (e) => {
    const retryBtn = e.target.closest('[data-retry]');
    if (retryBtn) { retryFile(retryBtn.dataset.retry); return; }
    const delBtn = e.target.closest('[data-del]');
    if (delBtn) {
      const row = delBtn.closest('tr');
      deleteFile(delBtn.dataset.del, row);
      return;
    }
    const row = e.target.closest('tr[data-open]');
    if (row && row.dataset.open) openExcerpts(row.dataset.open);
  });

  // global escape closes whichever modal is open.
  const onKey = (e) => {
    if (e.key !== 'Escape') return;
    if (confirmModal.classList.contains('open')) { confirmAction = null; closeModal(confirmModal); }
    else if (uploadModal.classList.contains('open')) closeUpload();
    else if (excerptModal.classList.contains('open')) closeModal(excerptModal);
  };
  document.addEventListener('keydown', onKey);

  press(uploadBtn);
  bindPress(page);
  load();

  return () => {
    alive = false;
    document.removeEventListener('keydown', onKey);
    confirmModal.remove();
    uploadModal.remove();
    excerptModal.remove();
  };
}