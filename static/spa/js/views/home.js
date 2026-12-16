/* sage spa home view. launchpad: hero + composer that starts a session, plus a
   recent-sessions strip. ported from the old index.html launchpad + index.js. */

import { api } from '../api.js';
import { el, escapeHtml } from '../dom.js';
import { stagger, words, bindPress, enter } from '../motion.js';

// ensure the home stylesheet is loaded once.
function ensureStyles() {
  if (document.getElementById('home-css')) return;
  const link = document.createElement('link');
  link.id = 'home-css';
  link.rel = 'stylesheet';
  link.href = 'css/home.css';
  document.head.appendChild(link);
}

// create a session from the composer goal, then route to the workspace.
async function startSession(goal, mode) {
  const data = await api.post('/sessions', { goal, grounding_mode: mode });
  const sid = data.id || (data.session && data.session.id);
  if (!sid) throw new Error('no session id returned');
  // hand the goal to the workspace via sessionStorage so it can auto-send.
  sessionStorage.setItem('sage_pending_message', goal);
  return sid;
}

export default function mount(root, ctx) {
  ensureStyles();
  let mode = 'grounded';

  const hero = el('div', { class: 'hero' }, [
    el('h1', { text: 'What are you working on?' }),
    el('p', { text: 'Upload study materials or just start asking questions.' }),
  ]);

  const statusEl = el('span', { class: 'composer-toolbar__status', id: 'composer-status' });
  const modeBtn = el('button', {
    class: 'mode-btn',
    type: 'button',
    dataset: { mode: 'grounded' },
    title: 'Toggle: strict keeps to your files, normal adds general knowledge and web search',
    text: 'mode: normal',
  });
  const toolbar = el('div', { class: 'composer-toolbar' }, [
    el('span', { class: 'composer-toolbar__spacer' }),
    statusEl,
    modeBtn,
  ]);

  const textarea = el('textarea', {
    class: 'input-bar__textarea',
    id: 'message-input',
    placeholder: 'What do you want to learn?',
    rows: '1',
    'aria-label': 'Message',
  });
  const sendBtn = el('button', {
    class: 'input-bar__send',
    id: 'send-btn',
    'aria-label': 'Send',
    html: '<svg width="18" height="18" viewBox="0 0 18 18" fill="none" aria-hidden="true"><path d="M3 9l12-6-5 12v-6H3z" fill="currentColor"/></svg>',
  });
  const wrapper = el('div', { class: 'input-bar__wrapper' }, [
    textarea,
    el('div', { class: 'input-bar__actions' }, [sendBtn]),
  ]);

  const errorEl = el('div', { class: 'home-error', hidden: '' });
  const composer = el('div', { class: 'composer' }, [toolbar, wrapper, errorEl]);
  const recent = el('div', { class: 'recent', hidden: '' }, [
    el('div', { class: 'recent__title', text: 'Recent' }),
    el('div', { class: 'recent__list' }),
  ]);

  root.appendChild(el('div', { class: 'home' }, [hero, composer, recent]));

  function setError(msg) {
    errorEl.textContent = msg;
    errorEl.hidden = !msg;
  }

  // mode toggle.
  modeBtn.addEventListener('click', () => {
    mode = mode === 'strict' ? 'grounded' : 'strict';
    modeBtn.dataset.mode = mode;
    modeBtn.textContent = mode === 'strict' ? 'mode: strict' : 'mode: normal';
  });

  // autosize textarea.
  textarea.addEventListener('input', () => {
    textarea.style.height = 'auto';
    textarea.style.height = `${Math.min(textarea.scrollHeight, 120)}px`;
  });

  // submit.
  let busy = false;
  async function submit() {
    const goal = textarea.value.trim();
    if (!goal || busy) return;
    busy = true;
    sendBtn.disabled = true;
    setError('');
    try {
      const sid = await startSession(goal, mode);
      ctx.navigate(`/workspace?session=${encodeURIComponent(sid)}`);
    } catch (err) {
      setError(err.message || 'Could not start a session. Please try again.');
      busy = false;
      sendBtn.disabled = false;
    }
  }
  sendBtn.addEventListener('click', submit);
  textarea.addEventListener('keydown', (e) => {
    if (e.key === 'Enter' && !e.shiftKey) { e.preventDefault(); submit(); }
  });

  // load recent sessions into the strip.
  async function loadRecent() {
    try {
      const sessions = await api.get('/sessions');
      const list = recent.querySelector('.recent__list');
      if (!Array.isArray(sessions) || !sessions.length) { recent.hidden = true; return; }
      list.innerHTML = '';
      sessions.slice(0, 5).forEach((s) => {
        const card = el('div', { class: 'session-card' }, [
          el('span', { class: 'session-card__title', text: s.title || s.goal || 'Untitled session' }),
          el('span', { class: 'session-card__meta', text: s.phase || '' }),
        ]);
        card.addEventListener('click', () => {
          ctx.navigate(`/workspace?session=${encodeURIComponent(s.id)}`);
        });
        list.appendChild(card);
      });
      recent.hidden = false;
      stagger(list.children, { step: 40 });
    } catch (_) { /* recent strip is optional */ }
  }
  loadRecent();

  // entrance choreography: hero words cascade, then composer rises.
  words(hero.querySelector('h1'));
  enter(composer, { delay: 180 });
  bindPress(root);

  return () => { /* no timers/listeners to tear down */ };
}
