/* hash router. no build step, no server fallback needed: every route is a hash,
   so the static file server only ever serves the one shell. route changes fade
   the old view out and the new one in, so navigation reads as one surface. */

import { viewIn, viewOut } from './motion.js';

// routes map a hash path to a module loader. loaders are dynamic import() so a
// view's code only loads when first visited.
const routes = new Map();
let mountEl = null;
let currentCleanup = null;
let currentPath = null;
// generation counter: each render bumps it, and an async render only commits if
// its generation is still the latest. prevents a slow module load from clobbering
// a newer route the user already navigated to.
let generation = 0;

export function register(path, loader) {
  routes.set(path, loader);
}

export function mount(el) {
  mountEl = el;
  window.addEventListener('hashchange', () => render());
  render();
}

// navigate programmatically. setting the hash triggers the hashchange render.
export function navigate(path) {
  if (window.location.hash === `#${path}`) render();
  else window.location.hash = path;
}

export function current() {
  return currentPath;
}

function parseHash() {
  const raw = window.location.hash.replace(/^#/, '') || '/';
  // strip query string but keep it for the view to read
  const [path, query = ''] = raw.split('?');
  return { path: path || '/', query: new URLSearchParams(query) };
}

async function render() {
  const { path, query } = parseHash();
  const loader = routes.get(path) || routes.get('/');
  if (!loader || !mountEl) return;

  const myGen = ++generation;

  // load the module first (await). for the very first visit this is a network
  // fetch; afterwards the module is cached and this resolves immediately.
  let view;
  try {
    const mod = await loader();
    view = mod.default || mod;
  } catch (err) {
    console.error('sage: view failed to load', err);
    if (myGen === generation) {
      mountEl.innerHTML = '<div class="view-error">this page could not load.</div>';
    }
    return;
  }

  // a newer navigation happened while we were loading: bail, the newer render
  // owns the outlet now.
  if (myGen !== generation) return;

  // tear down the previous view so it can clear timers/listeners/observers.
  if (currentCleanup) {
    try { currentCleanup(); } catch (_) { /* a broken cleanup must not block nav */ }
    currentCleanup = null;
  }

  const swap = () => {
    mountEl.innerHTML = '';
    const outlet = document.createElement('div');
    outlet.className = 'view';
    outlet.style.cssText = 'flex:1;display:flex;flex-direction:column;min-height:0;overflow:hidden;';
    mountEl.appendChild(outlet);
    viewIn(outlet);
    try {
      const cleanup = view(outlet, { path, query, navigate });
      currentCleanup = typeof cleanup === 'function' ? cleanup : null;
    } catch (err) {
      console.error('sage: view failed to mount', err);
      outlet.innerHTML = '<div class="view-error">this page could not render.</div>';
    }
    currentPath = path;
  };

  // fade the outgoing view, then swap. motion.js's viewOut resolves immediately
  // when reduced motion is on, so this never adds latency for those users.
  const old = mountEl.firstElementChild;
  if (old) viewOut(old, swap);
  else swap();
}
