/* sage spa workspace core: rendering, messages, chips, math, mermaid.
   faithful port of the old sage-workspace.html script. every helper takes the
   shared `ws` context (state + dom refs) so nothing leaks to globals. */

import { escapeHtml as esc, sanitizeHtml } from '../dom.js';
import { enabled as motionOn } from '../motion.js';

export const API = '/api';
export const ARTIFACT_KIND = { DIAGRAM: 'mermaid', QUIZ: 'quiz', TODO: 'todo', FIGURE: 'figure' };
export const ARTIFACT_LOCAL_PREFIX = 'sage_artifact_';
export const TOOL_STATUS = {
  web_search: 'searching the web…',
  generate_mermaid: 'generating mermaid…',
  generate_quiz: 'generating quiz…',
  generate_todo: 'generating todo list…',
  generate_study_plan: 'generating study plan…',
  generate_figure: 'drawing figure…',
  record_step_actions: 'recording next steps…',
};
export const PHASE_LABELS = {
  setup: 'Getting started', probe: 'Diagnostic', plan: 'Planning', teach: 'Teaching',
  check: 'Quick check', remediate: 'Reviewing', final_quiz: 'Final quiz', complete: 'Complete',
};

export function phaseLabel(phase) {
  return PHASE_LABELS[phase] || phase;
}

// svg allowlist for model-generated figure fragments. a malformed generation
// cannot smuggle scripts, event handlers, or external references into the page.
const SVG_SAFE_TAGS = new Set([
  'svg', 'g', 'defs', 'symbol', 'title', 'desc', 'style', 'figure', 'figcaption',
  'div', 'span', 'p', 'h1', 'h2', 'h3', 'h4', 'em', 'strong', 'b', 'i', 'br', 'hr',
  'path', 'rect', 'circle', 'ellipse', 'line', 'polyline', 'polygon', 'text',
  'tspan', 'textPath', 'marker', 'clipPath', 'linearGradient', 'radialGradient',
  'stop', 'pattern', 'use', 'image', 'switch', 'a',
]);

export function sanitizeFigureHtml(html) {
  const doc = new DOMParser().parseFromString(html, 'text/html');
  const walker = document.createTreeWalker(doc.body, NodeFilter.SHOW_ELEMENT);
  const drop = [];
  let node = walker.nextNode();
  while (node) {
    if (!SVG_SAFE_TAGS.has(node.tagName.toLowerCase())) drop.push(node);
    node = walker.nextNode();
  }
  drop.forEach((el) => el.remove());
  // css can carry network exfiltration beacons (url(...)) or import foreign
  // sheets (@import); figures never need either. fragment refs like
  // url(#gradient)/url(#marker) are internal svg plumbing, so they stay.
  const stripCssUrls = (css) => css
    .replace(/@import[^;]*;?/gi, '')
    .replace(/url\(\s*['"]?([^'")]*)['"]?\s*\)/gi, (m, target) =>
      String(target).trim().startsWith('#') ? m : '');
  doc.querySelectorAll('style').forEach((el) => {
    el.textContent = stripCssUrls(el.textContent || '');
  });
  doc.body.querySelectorAll('*').forEach((el) => {
    [...el.attributes].forEach((attr) => {
      const name = attr.name.toLowerCase();
      const value = (attr.value || '').trim().toLowerCase();
      if (name.startsWith('on') || name === 'href' || name === 'xlink:href' || name === 'src' || name === 'srcset') {
        el.removeAttribute(attr.name);
      } else if (name === 'style') {
        if (/position\s*:\s*fixed/i.test(value) || /@import/i.test(value)) {
          el.removeAttribute(attr.name);
        } else {
          const cleaned = stripCssUrls(attr.value || '');
          if (cleaned !== attr.value) el.setAttribute(attr.name, cleaned);
        }
      } else if (value.includes('javascript:') || value.includes('data:text/html')) {
        el.removeAttribute(attr.name);
      }
    });
  });
  return doc.body.innerHTML;
}

// convert inline [cit:chunk_id:start:end] markers the model writes into citation
// chips (linking to the source file) instead of leaking raw cit text.
export function renderInlineCitations(text, ws) {
  if (!text || typeof text !== 'string') return text;
  const chips = [];
  const out = text.replace(/\[cit:([a-zA-Z0-9-]+)(?::([0-9]+))?(?::([0-9]+))?\]/g, (m, id) => {
    const file = (ws.currentSessionFiles || []).find((f) => id && f.display_name);
    const label = file ? file.display_name : id;
    const token = `@@CIT${chips.length}@@`;
    chips.push(`<span class="cite cite--inline" title="${esc(label)}">&#128279; ${esc(label)}</span>`);
    return token;
  });
  return { text, out, chips };
}

export function renderMd(text) {
  if (!window.marked) return esc(text);
  return window.marked.parse(text, { breaks: true, gfm: true });
}

// attribute-safe escape for interpolated html attributes.
export function escAttr(s) {
  return esc(s).replace(/"/g, '&quot;').replace(/'/g, '&#39;');
}

// lazy mermaid load: the workspace is the only view that renders diagrams, so
// the ~1mb renderer is fetched on first workspace visit, not at shell boot.
let mermaid_load_state = 'idle'; // idle | loading | ready | failed
export function ensureMermaid() {
  if (window.mermaid) { mermaid_load_state = 'ready'; return Promise.resolve(true); }
  if (mermaid_load_state === 'ready') return Promise.resolve(true);
  if (mermaid_load_state === 'failed') return Promise.resolve(false);
  if (mermaid_load_state === 'loading') {
    return new Promise((resolve) => { mermaid_waiters.push(resolve); });
  }
  mermaid_load_state = 'loading';
  return new Promise((resolve) => {
    mermaid_waiters.push(resolve);
    const script = document.createElement('script');
    script.src = 'https://cdn.jsdelivr.net/npm/mermaid@11/dist/mermaid.min.js';
    script.onload = () => {
      mermaid_load_state = 'ready';
      if (window.mermaid) {
        window.mermaid.initialize({
          startOnLoad: false, securityLevel: 'strict', theme: 'dark',
          themeVariables: {
            primaryColor: '#383835', primaryTextColor: '#f0efe8', primaryBorderColor: '#c4a7e7',
            lineColor: '#7a7872', secondaryColor: '#2f2f2c', tertiaryColor: '#1a1a19',
            fontFamily: "'Newsreader', Georgia, serif",
          },
        });
      }
      mermaid_waiters.splice(0).forEach((fn) => fn(true));
    };
    script.onerror = () => {
      mermaid_load_state = 'failed';
      mermaid_waiters.splice(0).forEach((fn) => fn(false));
    };
    document.head.appendChild(script);
  });
}
const mermaid_waiters = [];

// mathjax typeset, throttled so streaming deltas don't re-typeset every frame.
// typeset must complete before the word-entrance animation re-wraps the bubble,
// or the in-flight typeset dies and raw $...$ leaks to the screen.
export function renderMath(ws, force = false) {
  if (!(window.MathJax && MathJax.typesetPromise)) return Promise.resolve();
  const now = Date.now();
  if (!force && now - ws.last_math_typeset < 400) return Promise.resolve();
  ws.last_math_typeset = now;
  return MathJax.typesetPromise([ws.box]).catch(() => {});
}

export function buildMermaidElement(source) {
  const inner = document.createElement('div');
  inner.className = 'mermaid';
  inner.textContent = source;
  return inner;
}

export async function renderMermaidIn(container, source) {
  const inner = buildMermaidElement(source);
  container.innerHTML = '';
  container.appendChild(inner);
  try {
    if (window.mermaid && window.mermaid.run) {
      await window.mermaid.run({ nodes: [inner] });
      return true;
    }
    container.innerHTML = '<div class="artifact-card__diagram-error">Diagrams are unavailable while the renderer is offline. Ask Sage to describe it in text.</div>';
    return false;
  } catch (e) {
    container.innerHTML = '<div class="artifact-card__diagram-error">The diagram could not be rendered. Ask Sage to regenerate.</div>';
    return false;
  }
}

// render mermaid blocks that markdown emitted as ```mermaid fenced code.
export function renderChatMermaid(root) {
  const targets = (root || ws_box_root).querySelectorAll('pre > code.language-mermaid');
  if (!targets.length) return;
  if (!window.mermaid || !window.mermaid.run) {
    targets.forEach((code) => {
      const fallback = document.createElement('div');
      fallback.className = 'artifact-card__diagram-error';
      fallback.textContent = 'Diagrams are unavailable while the renderer is offline. Ask Sage to describe it in text.';
      code.parentElement.replaceWith(fallback);
    });
    return;
  }
  const nodes = [];
  targets.forEach((code) => {
    const pre = code.parentElement;
    const wrap = document.createElement('div');
    wrap.className = 'mermaid';
    wrap.textContent = code.textContent || '';
    pre.replaceWith(wrap);
    nodes.push(wrap);
  });
  window.mermaid.run({ nodes }).catch(() => {});
}

let ws_box_root = null; // set by createCore; renderChatMermaid defaults to the chat box.

// word-by-word entrance for prose. skips code/math nodes; delay is capped so a
// long paragraph doesn't take seconds to appear. safety net forces visibility
// after the cascade so a dropped animationend can't leave text invisible.
export function wrapWords(container) {
  try {
    if (!container || !motionOn()) return;
    if (container.dataset.wordWrapped === '1') return;
    let word_idx = 0;
    function walk(node) {
      try {
        if (node.nodeType === 1) {
          const tag = node.tagName;
          if (tag === 'PRE' || tag === 'CODE' || tag === 'SCRIPT' || tag === 'STYLE') return;
          if (node.classList && node.classList.contains('word')) return;
          const children = Array.from(node.childNodes);
          children.forEach(walk);
        } else if (node.nodeType === 3) {
          const text = node.textContent;
          if (!text || !text.trim()) return;
          if (text.includes('$') || text.includes('\\(') || text.includes('\\[')) return;
          const parent = node.parentElement;
          if (parent && parent.closest && parent.closest('pre,code')) return;
          const tokens = text.split(/(\s+)/);
          if (tokens.length === 1 && tokens[0] === '') return;
          const frag = document.createDocumentFragment();
          tokens.forEach((tok) => {
            if (tok === '') return;
            if (/^\s+$/.test(tok)) {
              frag.appendChild(document.createTextNode(tok));
            } else {
              const span = document.createElement('span');
              span.className = 'word';
              span.textContent = tok;
              span.style.animationDelay = `${Math.min(word_idx * 32, 2000)}ms`;
              word_idx += 1;
              frag.appendChild(span);
            }
          });
          if (frag.childNodes.length) node.replaceWith(frag);
        }
      } catch (e) { /* a bad node never blocks the rest */ }
    }
    walk(container);
    container.dataset.wordWrapped = '1';
    const words = container.querySelectorAll('.word');
    if (words.length) {
      const max_delay = Math.min((words.length - 1) * 32, 2000) + 400;
      setTimeout(() => {
        words.forEach((w) => {
          if (getComputedStyle(w).opacity === '0') {
            w.style.opacity = '1';
            w.style.transform = 'none';
          }
        });
      }, max_delay + 50);
    }
  } catch (e) { /* never throw into the render path */ }
}

export function animateWords(element) {
  try { wrapWords(element); } catch (e) { /* noop */ }
}

export function wrapQuizWords(card) {
  try {
    if (!card || !motionOn()) return;
    // qtext uses the typewriter animation, skip word-wrapping to avoid double animation
    card.querySelectorAll('.artifact-card__quiz-question').forEach((qtext) => {
      if (qtext.dataset.wordWrapped === '1') return;
      if (qtext.querySelector('.word')) return;
      wrapWords(qtext);
    });
  } catch (e) { /* noop */ }
}

// reveal a freshly-built card: add .visible (css transition) + word entrance.
export function showCard(card) {
  setTimeout(() => {
    card.classList.add('visible');
    wrapQuizWords(card);
  }, 60);
}

export function formatMarker(n) {
  return `ARTIFACT · ${String(n).padStart(2, '0')}`;
}

// todo checked-state persists per artifact across reloads.
export function todoStorageKey(artifactId) {
  return `${ARTIFACT_LOCAL_PREFIX}todo_${artifactId}`;
}
export function loadTodoState(artifactId) {
  try {
    const raw = localStorage.getItem(todoStorageKey(artifactId));
    if (!raw) return {};
    const parsed = JSON.parse(raw);
    return parsed && typeof parsed === 'object' ? parsed : {};
  } catch (e) { return {}; }
}
export function saveTodoState(artifactId, state) {
  try { localStorage.setItem(todoStorageKey(artifactId), JSON.stringify(state)); } catch (e) { /* noop */ }
}

// ---- composer status / error / toast -------------------------------------

export function setComposerStatus(ws, message) {
  if (ws.composerStatus) ws.composerStatus.textContent = message || '';
}

export function setComposerError(ws, message) {
  if (!ws.composerError) return;
  if (!message) {
    ws.composerError.hidden = true;
    ws.composerError.textContent = '';
    return;
  }
  ws.composerError.hidden = false;
  ws.composerError.textContent = message;
}

export function clearComposerError(ws) {
  setComposerError(ws, '');
}

export function showComposerToast(ws, text) {
  const el = ws.composerToast;
  if (!el) return;
  el.textContent = text;
  el.style.display = 'flex';
  clearTimeout(el._t);
  el._t = setTimeout(() => { el.style.display = 'none'; }, 4500);
}

export function toolStatusText(ev) {
  const authored = typeof ev.status === 'string' ? ev.status.trim() : '';
  if (authored) return authored;
  const name = String(ev.tool || ev.name || '').toLowerCase();
  if (TOOL_STATUS[name]) return TOOL_STATUS[name];
  return name ? `running ${name.replace(/_/g, ' ')}…` : 'working…';
}

// ---- citation / source / action chips ------------------------------------

export function labelForChunk(chunk_id, chunks) {
  const match = (chunks || []).find((c) => c && (c.id === chunk_id || c.chunk_id === chunk_id));
  if (!match) return `chunk ${String(chunk_id ?? '').slice(0, 8)}`;
  const label = match.display_name || match.title || match.file_name || match.document || match.source || (typeof match.file === 'string' ? match.file : null);
  return label || `chunk ${String(chunk_id ?? '').slice(0, 8)}`;
}

function appendChipsRow(message_el) {
  const row = document.createElement('div');
  row.className = 'cite-row';
  message_el.appendChild(row);
  return row;
}

export function appendCitationChips(message_el, ids, chunks) {
  if (!message_el || !ids.length) return;
  const row = appendChipsRow(message_el);
  ids.forEach((id) => {
    const chip = document.createElement('span');
    chip.className = 'cite';
    chip.textContent = labelForChunk(id, chunks);
    row.appendChild(chip);
  });
}

export function appendWebSourceChips(message_el, sources) {
  if (!message_el || !(sources || []).length) return;
  const row = appendChipsRow(message_el);
  sources.forEach((s) => {
    if (!s || !s.url) return;
    const a = document.createElement('a');
    a.className = 'cite';
    a.href = s.url;
    a.target = '_blank';
    a.rel = 'noopener';
    a.textContent = s.title || s.url;
    row.appendChild(a);
  });
  if (!row.children.length) row.remove();
}

// follow-up actions the model emitted render as buttons directly under the reply.
export function appendActionChips(ws, message_el, actions) {
  if (!message_el || !(actions || []).length) return;
  const row = document.createElement('div');
  row.className = 'msg-actions';
  actions.forEach((action) => {
    if (!action) return;
    const btn = document.createElement('button');
    btn.className = 'cite action-btn';
    btn.type = 'button';
    const label = action.label || action.id || 'continue';
    btn.textContent = label;
    btn.setAttribute('aria-label', String(label));
    const action_id = String(action.id || '').toLowerCase();
    btn.onclick = () => {
      if (action_id.includes('ask_question')) { ws.input.focus(); return; }
      // hidden continue: the server advances the plan and tells the model what
      // to teach next; no visible user bubble, no typed prompt
      if (action_id === 'continue') { ws.input.value = '[continue-lesson]'; ws.sendMessage(); return; }
      if (action.prompt) { ws.input.value = action.prompt; ws.sendMessage(); }
    };
    row.appendChild(btn);
  });
  if (row.children.length) message_el.appendChild(row);
}

// ---- message builders -----------------------------------------------------

export function addMessage(ws, role, content, options = {}) {
  const box = ws.box;
  // Collapse consecutive identical user messages (e.g. repeated "got it" confirmations)
  if (role === 'user' && typeof content === 'string') {
    const allMsgs = box.querySelectorAll('.msg');
    const last = allMsgs[allMsgs.length - 1];
    if (last && last.classList.contains('msg--user')) {
      const bubbleText = last.querySelector('.msg__bubble')?.dataset.rawContent || '';
      if (bubbleText === content) {
        let n = parseInt(last.dataset.repeatCount || '1', 10) + 1;
        last.dataset.repeatCount = String(n);
        const counter = last.querySelector('.repeat-counter');
        if (counter) { counter.textContent = `×${n}`; }
        else {
          const c = document.createElement('span');
          c.className = 'repeat-counter';
          c.textContent = '×2';
          last.querySelector('.msg__role').appendChild(c);
        }
        box.scrollTop = box.scrollHeight;
        return last;
      }
    }
    // store raw content for future comparisons
    options = Object.assign({ _raw: content }, options);
  }
  const d = document.createElement('div');
  d.className = `msg msg--${role}`;
  // history re-render: skip the arrival animation so a reload paints instantly
  // instead of replaying the cascade over every stored message.
  if (options.instant) d.classList.add('msg--instant');
  let html = `<div class="msg__role">${role === 'user' ? 'You' : 'Sage'}</div><div class="msg__bubble">`;
  if (options.attachments) {
    html += `<div style="display:flex;flex-wrap:wrap;gap:var(--space-2);margin-bottom:var(--space-3)">${options.attachments.map((a) => {
      const ext = a.split('.').pop();
      return `<div style="display:flex;align-items:center;gap:6px;padding:4px 10px;background:var(--surface-raised);border-radius:var(--r);font-size:12px"><span style="width:16px;height:16px;border-radius:var(--r);display:grid;place-items:center;font-size:8px;font-weight:700;color:#fff;background:${ext === 'pdf' ? 'var(--love)' : ext === 'tex' ? 'var(--pine)' : '#5a8a4a'}">${esc(ext.toUpperCase())}</span>${esc(a)}</div>`;
    }).join('')}</div>`;
  }
  if (options.thinking) {
    html += `<div style="margin:var(--space-2) 0;padding:var(--space-3) var(--space-4);background:var(--surface);border-radius:var(--r);font-size:13px;color:var(--meta);font-style:italic;line-height:1.6"><strong style="color:var(--muted);font-weight:500;font-style:normal">Thinking…</strong> ${esc(options.thinking)}</div>`;
  }
  let rendered_html;
  if (role === 'assistant') {
    const cit = renderInlineCitations(content, ws);
    let md = renderMd(cit.out);
    cit.chips.forEach((chip, i) => { md = md.split(`@@CIT${i}@@`).join(chip); });
    rendered_html = sanitizeHtml(md);
  } else {
    rendered_html = esc(content);
  }
  html += `${rendered_html}</div>`;
  d.innerHTML = html;
  if (options._raw) d.querySelector('.msg__bubble').dataset.rawContent = options._raw;
  box.appendChild(d);
  if (role === 'assistant' && !options.no_word_anim) {
    renderChatMermaid(d);
    renderMath(ws, true).then(() => {
      const bubble = d.querySelector('.msg__bubble');
      if (bubble) wrapWords(bubble);
    });
  } else if (role === 'assistant') {
    renderMath(ws, true);
    renderChatMermaid(d);
  }
  box.scrollTop = box.scrollHeight;
  return d;
}

export function addTypingIndicator(ws) {
  removeTypingIndicator(ws);
  const d = document.createElement('div');
  d.className = 'msg msg--assistant';
  d.id = 'typing-indicator';
  d.innerHTML = `<div class="msg__role">Sage</div><div class="msg__bubble"><div class="typing-indicator"><div class="typing-indicator__bar"></div></div></div>`;
  ws.box.appendChild(d);
  ws.box.scrollTop = ws.box.scrollHeight;
  return d;
}

export function removeTypingIndicator(ws) {
  const el = ws.box.querySelector('#typing-indicator');
  if (el) el.remove();
}

// never allow two streaming bubbles: drop a stale one so ids stay unique and
// the typer can't append into an old turn's message ("wrong message" bug).
export function addStreamingMessage(ws) {
  const stale = ws.box.querySelector('#streaming-msg');
  if (stale) stale.remove();
  const d = document.createElement('div');
  d.className = 'msg msg--assistant';
  d.id = 'streaming-msg';
  d.innerHTML = `<div class="msg__role">Sage</div><div class="msg__bubble" id="streaming-bubble"></div>`;
  ws.box.appendChild(d);
  ws.box.scrollTop = ws.box.scrollHeight;
  return ws.box.querySelector('#streaming-bubble');
}

// plan sidebar row. tint borrows the topic's mastery estimate.
export function planRowHtml(n, ws) {
  const glyph = n.status === 'done' ? '&#10003;' : n.status === 'current' ? '&#9654;' : '&#9675;';
  const color = n.status === 'done' ? 'var(--foam)' : n.status === 'current' ? 'var(--accent)' : 'var(--meta)';
  const m = ws.lastMasteryByLabel[(n.title || '').toLowerCase()];
  const tint = m != null ? ` border-left:2px solid ${m >= 0.7 ? 'var(--foam)' : m >= 0.4 ? 'var(--gold)' : 'var(--love)'};` : '';
  return `<div class="sidebar__item"${tint}><span style="font-size:12px;width:16px;text-align:center;color:${color}">${glyph}</span><span class="sidebar__item-text">${esc(n.title)}</span></div>`;
}

// factory: bind the module helpers to a ws context and return the api surface.
export function createCore(ws) {
  ws_box_root = ws.box;
  return {
    esc, escAttr, sanitizeHtml, sanitizeFigureHtml, ensureMermaid,
    renderMd, renderMath, renderInlineCitations,
    renderMermaidIn, renderChatMermaid,
    wrapWords, animateWords, wrapQuizWords, showCard,
    setComposerStatus, setComposerError, clearComposerError, showComposerToast,
    toolStatusText,
    appendCitationChips, appendWebSourceChips, appendActionChips, labelForChunk,
    addMessage, addTypingIndicator, removeTypingIndicator, addStreamingMessage,
    planRowHtml, phaseLabel, formatMarker,
    loadTodoState, saveTodoState, todoStorageKey,
  };
}
