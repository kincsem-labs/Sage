/* sage motion system. one place that decides how things enter, exit, and stagger.
   the goal: everything feels like one continuous surface, not seven pages pasted
   together. respects prefers-reduced-motion in js, not just css. */

const mq = window.matchMedia('(prefers-reduced-motion: reduce)');

// reduced motion is read live so an os-level toggle mid-session is honored.
export function enabled() {
  return !mq.matches;
}

// standard entrance: add the rise class with an optional stagger delay.
// returns the element so callers can chain.
export function enter(el, { delay = 0, small = false } = {}) {
  if (!el) return el;
  if (!enabled() || delay <= 0) {
    // no animation needed: just make sure it's visible (defensive against a
    // half-applied animation leaving opacity 0).
    el.style.opacity = '';
    return el;
  }
  el.style.setProperty('--sage-delay', `${delay}ms`);
  el.classList.add(small ? 'sage-enter-small' : 'sage-enter');
  el.addEventListener('animationend', () => {
    el.classList.remove('sage-enter', 'sage-enter-small');
    el.style.removeProperty('--sage-delay');
  }, { once: true });
  return el;
}

// arrival-based stagger. this is the fix for the old nth-child brittleness:
// delays are assigned by position in the array at call time, so a list that
// grows later keeps a consistent rhythm instead of counting dom children.
export function stagger(els, { base = 0, step = 40, small = false } = {}) {
  const list = els instanceof Element ? [els] : Array.from(els || []);
  list.forEach((el, i) => enter(el, { delay: base + i * step, small }));
  return list;
}

// entrance for a whole container's children, called once content is in the dom.
export function staggerChildren(container, opts = {}) {
  if (!container) return;
  stagger(container.children, opts);
}

// view-outlet entrance: the whole new view rises+fades in as one piece. this is
// the route-level "connected" motion; individual items stagger on top of it.
export function viewIn(el) {
  if (!el) return el;
  if (!enabled()) { el.style.opacity = ''; return el; }
  el.classList.add('sage-view-in');
  el.addEventListener('animationend', () => {
    el.classList.remove('sage-view-in');
  }, { once: true });
  return el;
}

// view-outlet exit: fade the outgoing view down, then run done(). resolves
// immediately when motion is off so navigation never feels sluggish.
export function viewOut(el, done = () => {}) {
  if (!el || !enabled()) { done(); return; }
  el.classList.add('sage-view-out');
  let fired = false;
  const finish = () => {
    if (fired) return;
    fired = true;
    done();
  };
  el.addEventListener('animationend', finish, { once: true });
  // safety: if animationend never fires (tab hidden), finish anyway.
  setTimeout(finish, 220);
}

// exit: play the fade-out, then run done(). resolves immediately when motion is off.
export function exit(el, done = () => {}) {
  viewOut(el, done);
}

// word cascade for prose headings and assistant bubbles. skips code/math nodes.
// delay is capped so a long paragraph doesn't take seconds to appear.
export function words(container, { step = 26, cap = 1200 } = {}) {
  if (!container || !enabled()) return container;
  if (container.dataset.sageWords === '1') return container;
  let idx = 0;
  const walk = (node) => {
    if (node.nodeType === 1) {
      const tag = node.tagName;
      if (tag === 'PRE' || tag === 'CODE' || tag === 'SCRIPT' || tag === 'STYLE') return;
      if (node.classList && node.classList.contains('sage-word')) return;
      Array.from(node.childNodes).forEach(walk);
    } else if (node.nodeType === 3) {
      const text = node.textContent;
      if (!text || !text.trim()) return;
      // don't wrap inside math or code spans
      if (text.includes('$') || text.includes('\\(') || text.includes('\\[')) return;
      const parent = node.parentElement;
      if (parent && parent.closest && parent.closest('pre, code, .katex')) return;
      const frag = document.createDocumentFragment();
      text.split(/(\s+)/).forEach((tok) => {
        if (!tok) return;
        if (/^\s+$/.test(tok)) { frag.appendChild(document.createTextNode(tok)); return; }
        const span = document.createElement('span');
        span.className = 'sage-word';
        span.textContent = tok;
        span.style.setProperty('--sage-delay', `${Math.min(idx * step, cap)}ms`);
        idx += 1;
        frag.appendChild(span);
      });
      node.replaceWith(frag);
    }
  };
  walk(container);
  container.dataset.sageWords = '1';
  return container;
}

// micro press feedback for buttons. adds a brief scale-down on pointerdown.
export function press(el) {
  if (!el || !enabled()) return;
  const down = () => { el.style.transform = 'scale(0.96)'; };
  const up = () => { el.style.transform = ''; };
  el.addEventListener('pointerdown', down);
  el.addEventListener('pointerup', up);
 el.addEventListener('pointerleave', up);
}

// apply press() to every button inside a root. called after a view mounts.
export function bindPress(root) {
  if (!root) return;
  root.querySelectorAll('button').forEach(press);
}
