/* sage motion system — the remake.

   one vocabulary, one rhythm: surfaces arrive as a single connected piece.
   the old system staggered every card/word/message on its own delay, which
   read as a row of boxes popping into existence. that is gone.

   the rules now:
   - a view rises in ONCE as a whole (viewIn). children do not cascade.
   - things that ARRIVE later (a new message, a new card, a modal) get one
     soft arrival: a short fade with a 4px lift. nothing snaps, nothing waits.
   - static lists are simply present when the view lands; they do not animate
     item-by-item. stagger() is kept as a name but collapses to one unified
     fade so existing call sites stay calm instead of cascading.
   - prefers-reduced-motion collapses every animation to 0ms in css, and this
     module refuses to schedule any delay or wrap at all when it is on. */

const mq = window.matchMedia('(prefers-reduced-motion: reduce)');

// reduced motion is read live so an os-level toggle mid-session is honored.
export function enabled() {
  return !mq.matches;
}

// the single arrival. one soft fade + a 4px lift on the shared easing.
// returns the element so callers can chain. delay is opt-in and stays tiny.
export function arrive(el, { delay = 0 } = {}) {
  if (!el) return el;
  if (!enabled()) { el.style.opacity = ''; return el; }
  if (delay > 0) el.style.setProperty('--sage-delay', `${delay}ms`);
  el.classList.add('sage-arrive');
  el.addEventListener('animationend', () => {
    el.classList.remove('sage-arrive');
    el.style.removeProperty('--sage-delay');
  }, { once: true });
  return el;
}

// back-compat alias. enter() is now a single calm arrival, never a cascade.
export function enter(el, opts = {}) {
  return arrive(el, opts);
}

// stagger() used to hand every item its own increasing delay, so a list of
// cards popped in one at a time. the remake collapses that: the whole group
// arrives together as one piece (zero incremental delay). the signature is
// kept so view code does not have to change, but the behaviour is calm.
export function stagger(els, { step = 0, base = 0, small = false } = {}) {
  const list = els instanceof Element ? [els] : Array.from(els || []);
  if (!list.length) return list;
  if (!enabled()) { list.forEach((el) => { el.style.opacity = ''; }); return list; }
  // one unified fade for the group; ignore the per-item step entirely.
  list.forEach((el) => arrive(el, { delay: base }));
  return list;
}

// entrance for a whole container's children, called once content is in the dom.
// the remake treats the container as the single arriving piece.
export function staggerChildren(container, opts = {}) {
  if (!container) return;
  arrive(container, opts);
}

// view-outlet entrance: the whole new view rises+fades in as one piece. this is
// the route-level "connected" motion. individual items no longer stagger on top.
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

// words() used to wrap every word in its own animated span and cascade them.
// that is the "stuff appearing piece by piece" effect. the remake does not
// cascade prose: a heading or bubble simply arrives as one piece. kept as a
// name (home + core call it) but it now applies a single soft arrival to the
// container instead of per-word spans.
export function words(container, { step = 0, cap = 0 } = {}) {
  if (!container) return container;
  if (!enabled()) { container.style.opacity = ''; return container; }
  arrive(container);
  return container;
}

// micro press feedback for buttons. adds a brief scale-down on pointerdown.
export function press(el) {
  if (!el || !enabled()) return;
  const down = () => { el.style.transform = 'scale(0.97)'; };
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