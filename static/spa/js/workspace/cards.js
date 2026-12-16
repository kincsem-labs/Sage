/* sage spa workspace cards: artifact builders, probe/check/review batches,
   live grading, and the question-dedupe logic. faithful port of the old
   sage-workspace.html script. */

import { escapeHtml as esc, sanitizeHtml } from '../dom.js';
import {
  API, ARTIFACT_KIND, formatMarker, loadTodoState, saveTodoState,
  sanitizeFigureHtml, showCard, wrapQuizWords,
} from './core.js';

// ---- artifact card builders ------------------------------------------------

export function buildDiagramCard(envelope, artifact, core) {
  const card = document.createElement('article');
  card.className = 'artifact-card';
  card.dataset.kind = 'mermaid';
  card.setAttribute('aria-label', envelope.content.title);
  const marker = document.createElement('span');
  marker.className = 'artifact-card__marker';
  marker.textContent = formatMarker(artifact.number);
  const title = document.createElement('h3');
  title.className = 'artifact-card__title';
  title.textContent = envelope.content.title;
  const badge = document.createElement('span');
  badge.className = 'artifact-card__badge';
  badge.textContent = envelope.validation?.status === 'validated' ? 'validated' : 'rendering';
  const header = document.createElement('header');
  header.className = 'artifact-card__header';
  header.appendChild(marker);
  header.appendChild(title);
  header.appendChild(badge);
  const content = document.createElement('div');
  content.className = 'artifact-card__content';
  const type = document.createElement('span');
  type.className = 'artifact-card__type';
  type.textContent = envelope.content.diagram_type || 'diagram';
  const diagramWrap = document.createElement('div');
  diagramWrap.className = 'artifact-card__diagram';
  content.appendChild(type);
  content.appendChild(diagramWrap);
  const toggle = document.createElement('button');
  toggle.className = 'artifact-card__source-toggle';
  toggle.type = 'button';
  toggle.setAttribute('aria-expanded', 'false');
  toggle.setAttribute('aria-controls', `source-${artifact.id}`);
  toggle.innerHTML = '<svg class="artifact-card__source-toggle-chevron" width="10" height="10" viewBox="0 0 10 10" fill="none" aria-hidden="true"><path d="M3.5 2L7 5L3.5 8" stroke="currentColor" stroke-width="1.4" stroke-linecap="round" stroke-linejoin="round"/></svg> View source';
  const sourceEl = document.createElement('pre');
  sourceEl.className = 'artifact-card__source';
  sourceEl.id = `source-${artifact.id}`;
  sourceEl.textContent = envelope.content.source;
  toggle.onclick = () => {
    const open = sourceEl.classList.toggle('open');
    toggle.setAttribute('aria-expanded', String(open));
  };
  card.appendChild(header);
  card.appendChild(content);
  card.appendChild(toggle);
  card.appendChild(sourceEl);
  core.renderMermaidIn(diagramWrap, envelope.content.source);
  return card;
}

export function buildFigureCard(envelope, artifact) {
  const card = document.createElement('article');
  card.className = 'artifact-card';
  card.dataset.kind = 'figure';
  card.setAttribute('aria-label', envelope.content.title);
  const marker = document.createElement('span');
  marker.className = 'artifact-card__marker';
  marker.textContent = formatMarker(artifact.number);
  const title = document.createElement('h3');
  title.className = 'artifact-card__title';
  title.textContent = envelope.content.title;
  const badge = document.createElement('span');
  badge.className = 'artifact-card__badge';
  badge.textContent = 'rendered';
  const header = document.createElement('header');
  header.className = 'artifact-card__header';
  header.appendChild(marker);
  header.appendChild(title);
  header.appendChild(badge);
  const content = document.createElement('div');
  content.className = 'artifact-card__content artifact-card__figure-content';
  const wrap = document.createElement('div');
  wrap.className = 'artifact-card__figure';
  const clean = sanitizeFigureHtml(envelope.content.html || '');
  if (clean.includes('<svg')) {
    wrap.innerHTML = clean;
    // neutralize fixed pixel geometry: svg scales via viewBox, wrappers go auto,
    // otherwise a div hardcoded to the svg's native height clips it when the
    // card renders wider than the authored width
    wrap.querySelectorAll('svg').forEach((svg) => {
      svg.removeAttribute('width');
      svg.removeAttribute('height');
      svg.style.maxWidth = '100%';
      svg.style.height = 'auto';
    });
    wrap.querySelectorAll('div, span, figure').forEach((el) => {
      if (el.style.height && el.style.height.endsWith('px')) el.style.height = 'auto';
    });
  } else {
    wrap.innerHTML = '<div class="artifact-card__diagram-error">The figure could not be rendered. Ask Sage to regenerate.</div>';
  }
  content.appendChild(wrap);
  card.appendChild(header);
  card.appendChild(content);
  return card;
}

export function buildTodoCard(envelope, artifact) {
  const card = document.createElement('article');
  card.className = 'artifact-card';
  card.dataset.kind = 'todo';
  card.setAttribute('aria-label', envelope.content.title);
  const marker = document.createElement('span');
  marker.className = 'artifact-card__marker';
  marker.textContent = formatMarker(artifact.number);
  const title = document.createElement('h3');
  title.className = 'artifact-card__title';
  title.textContent = envelope.content.title;
  const badge = document.createElement('span');
  badge.className = 'artifact-card__badge';
  badge.textContent = 'validated';
  const header = document.createElement('header');
  header.className = 'artifact-card__header';
  header.appendChild(marker);
  header.appendChild(title);
  header.appendChild(badge);
  const list = document.createElement('ul');
  list.className = 'artifact-card__todo-list';
  list.setAttribute('role', 'list');
  const state = loadTodoState(artifact.id);
  envelope.content.items.forEach((item) => {
    const li = document.createElement('li');
    const btn = document.createElement('button');
    btn.className = 'artifact-card__todo-item';
    btn.type = 'button';
    const initial = state[item.id] !== undefined ? state[item.id] : item.done;
    btn.dataset.done = String(initial);
    btn.setAttribute('aria-pressed', String(initial));
    btn.setAttribute('aria-label', `${item.text} - toggle done`);
    const check = document.createElement('span');
    check.className = 'artifact-card__todo-check';
    check.setAttribute('aria-hidden', 'true');
    const text = document.createElement('span');
    text.className = 'artifact-card__todo-text';
    text.textContent = item.text;
    btn.appendChild(check);
    btn.appendChild(text);
    btn.onclick = () => {
      const next = btn.dataset.done !== 'true';
      btn.dataset.done = String(next);
      btn.setAttribute('aria-pressed', String(next));
      state[item.id] = next;
      saveTodoState(artifact.id, state);
    };
    li.appendChild(btn);
    list.appendChild(li);
  });
  card.appendChild(header);
  card.appendChild(list);
  return card;
}

export function buildQuizCard(envelope, artifact) {
  const card = document.createElement('article');
  card.className = 'artifact-card';
  card.dataset.kind = 'quiz';
  card.setAttribute('aria-label', 'Quiz');
  const marker = document.createElement('span');
  marker.className = 'artifact-card__marker';
  marker.textContent = formatMarker(artifact.number);
  const title = document.createElement('h3');
  title.className = 'artifact-card__title';
  title.textContent = 'Quiz';
  const badge = document.createElement('span');
  badge.className = 'artifact-card__badge';
  badge.textContent = 'validated';
  const header = document.createElement('header');
  header.className = 'artifact-card__header';
  header.appendChild(marker);
  header.appendChild(title);
  header.appendChild(badge);
  const content = document.createElement('div');
  content.className = 'artifact-card__content';
  envelope.content.questions.forEach((q, qi) => {
    const wrap = document.createElement('div');
    wrap.className = 'artifact-card__quiz-question';
    const qtext = document.createElement('div');
    qtext.className = 'artifact-card__quiz-qtext';
    qtext.textContent = `${qi + 1}. ${q.question}`;
    qtext.addEventListener('animationend', () => qtext.classList.add('typed'), { once: true });
    const options = document.createElement('div');
    options.className = 'artifact-card__quiz-options';
    options.setAttribute('role', 'radiogroup');
    options.setAttribute('aria-label', `Question ${qi + 1}`);
    const refs = [];
    q.options.forEach((opt, oi) => {
      const optBtn = document.createElement('button');
      optBtn.className = 'artifact-card__quiz-option';
      optBtn.type = 'button';
      optBtn.setAttribute('role', 'radio');
      optBtn.setAttribute('aria-checked', 'false');
      const radio = document.createElement('span');
      radio.className = 'artifact-card__quiz-radio';
      radio.setAttribute('aria-hidden', 'true');
      const text = document.createElement('span');
      text.textContent = opt;
      optBtn.appendChild(radio);
      optBtn.appendChild(text);
      optBtn.dataset.index = String(oi);
      refs.push(optBtn);
      options.appendChild(optBtn);
    });
    const explain = document.createElement('div');
    explain.className = 'artifact-card__quiz-explain';
    explain.hidden = true;
    const actions = document.createElement('div');
    actions.className = 'artifact-card__quiz-actions';
    const revealBtn = document.createElement('button');
    revealBtn.className = 'artifact-card__quiz-btn';
    revealBtn.type = 'button';
    revealBtn.textContent = 'Reveal answer';
    let revealed = false;
    let selected = null;
    const reveal = () => {
      revealed = true;
      refs.forEach((btn, idx) => {
        btn.setAttribute('aria-checked', String(idx === selected));
        btn.setAttribute('aria-disabled', 'true');
        if (idx === q.correct_index) {
          btn.classList.add(selected === idx ? 'correct' : 'reveal-correct');
        } else if (idx === selected) {
          btn.classList.add('incorrect');
        }
      });
      card.classList.add('revealed');
      if (selected === q.correct_index) {
        explain.textContent = q.explanation ? `Correct. ${q.explanation}` : 'Correct.';
      } else {
        explain.textContent = q.explanation ? `Not quite. ${q.explanation}` : 'Not quite. The marked option is correct.';
      }
      explain.hidden = false;
      revealBtn.textContent = 'Answer revealed';
      revealBtn.disabled = true;
    };
    refs.forEach((btn) => {
      btn.onclick = () => {
        if (revealed) return;
        selected = Number(btn.dataset.index);
        refs.forEach((b, idx) => {
          b.classList.toggle('selected', idx === selected);
          b.setAttribute('aria-checked', String(idx === selected));
        });
      };
    });
    revealBtn.onclick = reveal;
    actions.appendChild(revealBtn);
    wrap.appendChild(qtext);
    wrap.appendChild(options);
    wrap.appendChild(actions);
    wrap.appendChild(explain);
    content.appendChild(wrap);
  });
  card.appendChild(header);
  card.appendChild(content);
  return card;
}

export function buildErrorCard(kind, title, message, number) {
  const card = document.createElement('article');
  card.className = 'artifact-card';
  card.dataset.kind = kind;
  card.setAttribute('aria-label', title);
  const marker = document.createElement('span');
  marker.className = 'artifact-card__marker';
  marker.textContent = formatMarker(number);
  const t = document.createElement('h3');
  t.className = 'artifact-card__title';
  t.textContent = title;
  const badge = document.createElement('span');
  badge.className = 'artifact-card__badge';
  badge.textContent = 'unavailable';
  const header = document.createElement('header');
  header.className = 'artifact-card__header';
  header.appendChild(marker);
  header.appendChild(t);
  header.appendChild(badge);
  const fallback = document.createElement('div');
  fallback.className = 'artifact-card__fallback';
  fallback.textContent = message;
  card.appendChild(header);
  card.appendChild(fallback);
  return card;
}

// ---- probe / check card (interactive, one question per card) ---------------

export function buildProbeCard(question, ordinal, marker_text, on_select) {
  const card = document.createElement('article');
  card.className = 'artifact-card';
  card.dataset.kind = 'quiz';
  card.dataset.ordinal = String(ordinal);
  card.dataset.selected = '';
  card.dataset.rendered_at = String(Math.round(performance.now()));
  card.setAttribute('aria-label', `Question ${ordinal}`);
  const marker = document.createElement('span');
  marker.className = 'artifact-card__marker';
  marker.textContent = marker_text;
  const title = document.createElement('h3');
  title.className = 'artifact-card__title';
  title.textContent = `Question ${ordinal}`;
  const header = document.createElement('header');
  header.className = 'artifact-card__header';
  header.appendChild(marker);
  header.appendChild(title);
  const content = document.createElement('div');
  content.className = 'artifact-card__content';
  const wrap = document.createElement('div');
  wrap.className = 'artifact-card__quiz-question';
  const qtext = document.createElement('div');
  qtext.className = 'artifact-card__quiz-qtext';
  qtext.textContent = String(question.question || '');
  qtext.addEventListener('animationend', () => qtext.classList.add('typed'), { once: true });
  const options_el = document.createElement('div');
  options_el.className = 'artifact-card__quiz-options';
  options_el.setAttribute('role', 'radiogroup');
  options_el.setAttribute('aria-label', `Question ${ordinal}`);
  const option_buttons = [];
  (Array.isArray(question.options) ? question.options : []).forEach((opt, oi) => {
    const opt_btn = document.createElement('button');
    opt_btn.type = 'button';
    opt_btn.className = 'artifact-card__quiz-option';
    opt_btn.setAttribute('role', 'radio');
    opt_btn.setAttribute('aria-checked', 'false');
    const radio = document.createElement('span');
    radio.className = 'artifact-card__quiz-radio';
    radio.setAttribute('aria-hidden', 'true');
    const label = document.createElement('span');
    label.textContent = `${String.fromCharCode(65 + oi)}) ${opt}`;
    opt_btn.appendChild(radio);
    opt_btn.appendChild(label);
    opt_btn.onclick = () => {
      card.dataset.selected = String(oi);
      option_buttons.forEach((btn, idx) => {
        btn.classList.toggle('selected', idx === oi);
        btn.setAttribute('aria-checked', String(idx === oi));
      });
      on_select();
    };
    option_buttons.push(opt_btn);
    options_el.appendChild(opt_btn);
  });
  wrap.appendChild(qtext);
  wrap.appendChild(options_el);
  content.appendChild(wrap);
  card.appendChild(header);
  card.appendChild(content);
  return card;
}

// ---- live grade: color a card the moment grade_answer returns --------------

export function applyLiveGrade(ws, grade) {
  const qid = grade.question_id;
  if (!qid) return;
  const cards = [...ws.box.querySelectorAll('.artifact-card[data-kind="quiz"]')];
  let card = cards.find((c) => c.dataset.question_id === qid);
  if (!card) {
    // cards built by start_probe_batch don't carry the id; fall back to the
    // nth card for the nth graded question this turn
    const ungraded = cards.filter((c) => !c.classList.contains('graded'));
    if (ungraded.length === 1) card = ungraded[0];
    else return;
  }
  card.dataset.question_id = qid;
  card.classList.add('graded');
  const correct = Number(grade.correct_index);
  const chosen = Number(card.dataset.selected);
  const opts = [...card.querySelectorAll('.artifact-card__quiz-option')];
  const hasCorrect = Number.isFinite(correct) && correct >= 0;
  opts.forEach((btn, oi) => {
    btn.disabled = true;
    if (hasCorrect && oi === correct) btn.classList.add(chosen === correct ? 'correct' : 'reveal-correct');
    else if (oi === chosen && chosen !== correct) btn.classList.add('incorrect');
  });
  card.classList.add('revealed');
  const label = document.createElement('div');
  label.className = 'artifact-card__quiz-outcome';
  label.textContent = grade.outcome === 'correct' ? '\u2713 correct'
    : grade.outcome === 'incorrect' ? '\u2717 incorrect'
    : (grade.outcome || 'answered');
  if (grade.outcome === 'incorrect' && grade.explanation) {
    const explain = document.createElement('div');
    explain.className = 'artifact-card__quiz-explain';
    explain.textContent = `Not quite. ${grade.explanation}`;
    card.querySelector('.artifact-card__content').appendChild(explain);
  }
  card.querySelector('.artifact-card__content').appendChild(label);
  ws.core.renderMath(ws, false);
}

// ---- probe/check batch: questions render as cards below the reply ----------

export function startProbeBatch(ws, items, kind_label) {
  if (!Array.isArray(items) || !items.length) return;
  const entries = [];
  let send_btn = null;
  const submit = () => {
    if (!send_btn || send_btn.disabled) return;
    const parts = [];
    entries.forEach((entry) => {
      const sel = entry.card.dataset.selected;
      if (sel === '') return;
      parts.push(`${entry.card.dataset.ordinal}: ${String.fromCharCode(65 + Number(sel))}`);
      if (entry.question_id && ws.sessionId) {
        // checks grade through the same pipeline as probe/final questions so
        // mastery is recorded and a wrong answer drops the session to remediate;
        // the response also colors the card live (right/wrong at submit time)
        fetch(`${API}/sessions/${ws.sessionId}/quiz/${entry.question_id}/answer`, {
          method: 'POST', headers: { 'Content-Type': 'application/json' },
          body: JSON.stringify({ choice_index: Number(sel), idk: /don'?t know/i.test(String(((entry.item && entry.item.options) || [])[Number(sel)] || '')) }),
        }).then((r) => r.ok ? r.json() : null).then((body) => {
          if (body && body.result) applyLiveGrade(ws, { ...body.result, question_id: entry.question_id });
        }).catch(() => {});
      }
    });
    if (!parts.length) return;
    entries.forEach((entry) => entry.card.classList.add('sent'));
    send_btn.disabled = true;
    ws.queueProbeReply(parts.join('; '));
  };
  const update_state = () => {
    if (!send_btn) return;
    const open = entries.filter((entry) => !entry.card.classList.contains('sent'));
    const answered = open.filter((entry) => entry.card.dataset.selected !== '');
    answered.forEach((entry) => {
      if (!entry.card.dataset.answered_at) {
        entry.card.dataset.answered_at = String(Math.round(performance.now()));
      }
    });
    // the learner commits deliberately with the button; selecting the last
    // answer only arms it, never auto-fires
    send_btn.disabled = answered.length === 0;
  };
  const wrap = document.createElement('div');
  wrap.className = 'probe-wrap';
  const close = document.createElement('button');
  close.type = 'button';
  close.className = 'probe-close';
  close.setAttribute('aria-label', 'Dismiss questions');
  close.textContent = '\u00d7';
  close.onclick = () => { wrap.remove(); };
  wrap.appendChild(close);
  items.forEach((question, qi) => {
    const marker_text = kind_label === 'check'
      ? 'CHECK'
      : kind_label === 'final'
        ? `FINAL QUIZ \u00b7 ${String(qi + 1).padStart(2, '0')}`
        : `PROBE \u00b7 ${String(qi + 1).padStart(2, '0')}`;
    const card = buildProbeCard(question, qi + 1, marker_text, update_state);
    const qid = question && (question.question_id || question.id);
    if (qid) card.dataset.question_id = String(qid);
    entries.push({ card, question_id: qid, item: question });
    wrap.appendChild(card);
  });
  const actions = document.createElement('div');
  actions.className = 'probe-actions';
  send_btn = document.createElement('button');
  send_btn.type = 'button';
  send_btn.className = 'probe-send';
  send_btn.textContent = 'Send answers';
  send_btn.disabled = true;
  send_btn.onclick = submit;
  actions.appendChild(send_btn);
  wrap.appendChild(actions);
  // Checks render inline in the chat as part of Sage's message flow.
  const streamEl = ws.box.querySelector('#streaming-msg');
  if (streamEl) streamEl.remove();
  ws.box.appendChild(wrap);
  ws.box.scrollTop = ws.box.scrollHeight;
  entries.forEach((entry) => showCard(entry.card));
  ws.core.renderMath(ws, false);
}

// ---- review batch (FSRS spaced repetition) ---------------------------------

export function startReviewBatch(ws, items, marker) {
  if (!Array.isArray(items) || !items.length) return;
  const entries = [];
  let send_btn = null;
  const header_marker = marker || 'REVIEW';
  const submit = () => {
    if (!send_btn || send_btn.disabled) return;
    const grades = [];
    entries.forEach((entry) => {
      const sel = entry.card.dataset.selected;
      if (sel === '') return;
      const isIdk = /don'?t know/i.test(String(entry.item.options[Number(sel)] || ''));
      const isCorrect = Number(sel) === entry.item._correct_index;
      const outcome = isIdk ? 'idk' : (isCorrect ? 'correct' : 'incorrect');
      const latency_ms = entry.card.dataset.rendered_at
        ? Math.round(performance.now() - Number(entry.card.dataset.rendered_at))
        : null;
      grades.push({ card_id: entry.item._card_id, outcome, latency_ms });
    });
    entries.forEach((entry) => entry.card.classList.add('sent'));
    send_btn.disabled = true;
    gradeReviewBatch(ws, grades);
  };
  const update_state = () => {
    if (!send_btn) return;
    const open = entries.filter((e) => !e.card.classList.contains('sent'));
    const answered = open.filter((e) => e.card.dataset.selected !== '');
    // deliberate commit only: selecting the last card arms the button
    send_btn.disabled = answered.length === 0;
  };
  const wrap = document.createElement('div');
  wrap.className = 'probe-wrap';
  items.forEach((item, qi) => {
    const card = buildProbeCard(item, qi + 1, `${header_marker} \u00b7 ${String(qi + 1).padStart(2, '0')}`, update_state);
    // Track the correct answer so we can grade the review.
    const correct = (item.question && item.question.correct_index != null)
      ? item.question.correct_index
      : (item._correct_index != null ? item._correct_index : -1);
    entries.push({ card, item: { ...item, _correct_index: correct } });
    wrap.appendChild(card);
  });
  const actions = document.createElement('div');
  actions.className = 'probe-actions';
  send_btn = document.createElement('button');
  send_btn.type = 'button';
  send_btn.className = 'probe-send';
  send_btn.textContent = 'Submit review';
  send_btn.disabled = true;
  send_btn.onclick = submit;
  actions.appendChild(send_btn);
  wrap.appendChild(actions);
  const streamEl = ws.box.querySelector('#streaming-msg');
  if (streamEl) streamEl.remove();
  ws.box.appendChild(wrap);
  ws.box.scrollTop = ws.box.scrollHeight;
  entries.forEach((entry) => showCard(entry.card));
}

// review now starts only when the model calls the start_review tool, which
// returns the due cards. renders them into the same interactive card UI.
export function startReviewFromCards(ws, cards) {
  if (!Array.isArray(cards) || !cards.length) return;
  const items = cards.map((c) => {
    const q = (c.question && c.question.question) ? c.question : { question: '(question unavailable)', options: ['I do not know'] };
    const opts = Array.isArray(q.options) ? q.options.slice() : [];
    if (!opts.some((o) => /don'?t know/i.test(String(o)))) opts.push("I don't know");
    return { question: q.question, options: opts, _card_id: c.card_id, _topic: c.topic, _correct_index: q.correct_index };
  });
  startReviewBatch(ws, items, 'REVIEW');
}

export async function gradeReviewBatch(ws, grades) {
  if (!ws.sessionId || !grades.length) return;
  let done = 0;
  for (const g of grades) {
    try {
      // Grade by card id within this session (per-session mastery/review).
      await fetch(`${API}/sessions/${ws.sessionId}/review/${g.card_id}/grade`, {
        method: 'POST',
        headers: { 'Content-Type': 'application/json' },
        body: JSON.stringify({ outcome: g.outcome, latency_ms: g.latency_ms }),
      });
    } catch (e) { /* best-effort */ }
    done++;
  }
  ws.core.showComposerToast(ws, `Reviewed ${done} card${done === 1 ? '' : 's'}. Spacing them out so they stick.`);
}

// ---- answered-question re-render (persisted history) -----------------------

export function renderAnsweredQuestions(ws, questions) {
  const wrap = document.createElement('div');
  wrap.className = 'probe-wrap';
  questions.forEach((q, qi) => {
    const marker = q.kind === 'probe' ? 'PROBE' : q.kind === 'final' ? 'FINAL QUIZ' : 'CHECK';
    const card = buildProbeCard(
      { question: q.question, options: Array.isArray(q.options) ? q.options : [] },
      qi + 1,
      marker,
      () => {}
    );
    card.classList.add('sent');
    if (q.user_choice != null) {
      card.dataset.selected = String(q.user_choice);
    }
    const hasCorrect = typeof q.correct_index === 'number' && q.correct_index >= 0;
    const chosen = q.user_choice;
    const option_buttons = [...card.querySelectorAll('.artifact-card__quiz-option')];
    option_buttons.forEach((btn, oi) => {
      if (hasCorrect && oi === q.correct_index) btn.classList.add('correct');
      if (oi === chosen) btn.classList.add('selected');
      if (hasCorrect && oi === chosen && oi !== q.correct_index) btn.classList.add('wrong');
      btn.setAttribute('aria-checked', String(oi === chosen));
    });
    const outcome = document.createElement('div');
    outcome.className = 'artifact-card__quiz-outcome';
    outcome.textContent = q.status === 'skipped' ? 'skipped' : (q.outcome === 'correct' ? '\u2713 correct' : q.outcome === 'incorrect' ? '\u2717 incorrect' : q.outcome || 'answered');
    card.querySelector('.artifact-card__content').appendChild(outcome);
    wrap.appendChild(card);
    showCard(card);
  });
  if (wrap.children.length) {
    ws.box.appendChild(wrap);
    ws.core.renderMath(ws, false);
  }
}

// ---- question dedupe: strip restated stems/options from prose --------------

export function stripQuestionText(text, item, index) {
  try {
    if (!item || typeof text !== 'string' || !text) return text;
    const escRe = (s) => String(s).replace(/[.*+?^${}()|[\]\\]/g, '\\$&');
    let out = text;
    const stem = item.question || '';
    const opts = Array.isArray(item.options) ? item.options : [];
    opts.forEach((opt, i) => {
      const letter = String.fromCharCode(65 + i);
      if (!opt) return;
      const re = new RegExp('(?:^|\\n)[ \\t]*(?:[\\-\\*\u2022]\\s*)?\\(?' + letter + '\\)?[ .]?[ \\t]*' + escRe(opt) + '(?=\\n|$)', 'g');
      out = out.replace(re, '');
    });
    if (stem) {
      const numPrefix = index != null && index >= 0 ? '(?:' + (index + 1) + '[.)]\\s*)?' : '';
      out = out.replace(new RegExp('(?:^|\\n)[ \\t]*' + numPrefix + escRe(stem) + '\\s*(?:\\n|$)', 'g'), '\n');
    }
    out = out.replace(/\n{3,}/g, '\n\n').replace(/^\s+|\s+$/g, '');
    return out;
  } catch (_) { return text; }
}

export function dedupeQuestionText(ws, text) {
  if (!ws.pendingCards.length) return text;
  let out = text;
  for (const p of ws.pendingCards) {
    if (!p.items || !Array.isArray(p.items)) continue;
    p.items.forEach((item, i) => { out = stripQuestionText(out, item, i); });
  }
  return out;
}

export function stripAllQuestions(text, quiz) {
  if (!Array.isArray(quiz) || !quiz.length) return text;
  let out = text;
  quiz.forEach((q, i) => { if (q && q.question) out = stripQuestionText(out, q, i); });
  return out;
}

// ---- artifact append: route an envelope to the right builder ---------------
// NOTE: the old page appended these to a no-op `diagramBody` shim (the right
// rail was removed), so tool_result artifacts were silently dropped. here they
// render inline in the chat flow, which is where the interactive probe/review
// cards already live — one continuous surface, nothing discarded.

function wrapArtifactInChat(ws, element) {
  const wrap = document.createElement('div');
  wrap.className = 'probe-wrap artifact-wrap';
  wrap.appendChild(element);
  ws.box.appendChild(wrap);
  ws.box.scrollTop = ws.box.scrollHeight;
}

export function appendArtifact(ws, envelope) {
  const kind = envelope.kind;
  const number = ++ws.artifactCounter;
  const artifact = { id: envelope.output_id, kind, number, element: null };
  let element = null;
  if (kind === ARTIFACT_KIND.DIAGRAM) {
    element = buildDiagramCard(envelope, artifact, ws.core);
  } else if (kind === ARTIFACT_KIND.FIGURE) {
    element = buildFigureCard(envelope, artifact);
  } else if (kind === ARTIFACT_KIND.TODO) {
    element = buildTodoCard(envelope, artifact);
  } else if (kind === ARTIFACT_KIND.QUIZ) {
    element = buildQuizCard(envelope, artifact);
  } else {
    element = buildErrorCard('chat', 'Unsupported artifact', 'This artifact kind is not displayed.', number);
  }
  artifact.element = element;
  ws.artifacts.push(artifact);
  wrapArtifactInChat(ws, element);
  showCard(element);
  return artifact;
}

export function appendPlanDiagramCard(ws, plan_diagram) {
  const source = plan_diagram && plan_diagram.source;
  if (!source) return;
  const number = ++ws.artifactCounter;
  const envelope = {
    kind: ARTIFACT_KIND.DIAGRAM,
    output_id: `plan-diagram-${number}`,
    content: {
      title: ws.sessionGoal || 'Lesson plan',
      source,
      diagram_type: plan_diagram.diagram_type || 'flowchart'
    },
    validation: { status: 'validated' }
  };
  const artifact = { id: envelope.output_id, kind: envelope.kind, number, element: null };
  const element = buildDiagramCard(envelope, artifact, ws.core);
  const marker = element.querySelector('.artifact-card__marker');
  if (marker) marker.textContent = 'PLAN \u00b7 GRAPH';
  artifact.element = element;
  ws.artifacts.push(artifact);
  wrapArtifactInChat(ws, element);
  showCard(element);
  // Button-first: also pop open the sidebar plan section so the node list is visible.
  try { ws.openPlanSection(); } catch (_) { /* noop */ }
}
