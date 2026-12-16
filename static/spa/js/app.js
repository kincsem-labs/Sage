/* spa bootstrap — the remake. the shell is one masthead plus an outlet; there
   is no drawer, no sections, nothing to collapse. app.js only registers routes,
   syncs the active nav link, and boots the router. views are lazy-loaded so
   first paint stays fast. */

import * as router from './router.js';
import { bindPress } from './motion.js';

// route table. each loader returns a module whose default is a view function
// (mountEl, ctx) => cleanup.
router.register('/', () => import('./views/home.js'));
router.register('/workspace', () => import('./views/workspace.js'));
router.register('/library', () => import('./views/library.js'));
router.register('/sessions', () => import('./views/sessions.js'));
router.register('/settings', () => import('./views/settings.js'));
router.register('/health', () => import('./views/health.js'));

// active nav link. the workspace session link stays active for any /workspace
// route (it carries a ?session= query).
function syncNav() {
  const hash = window.location.hash.replace(/^#/, '') || '/';
  document.querySelectorAll('.nav-link').forEach((link) => {
    const href = link.dataset.nav || '';
    const active = href && (hash === href || (href.startsWith('/workspace') && hash.startsWith('/workspace')));
    link.classList.toggle('active', !!active);
  });
}
window.addEventListener('hashchange', syncNav);

// micro press feedback on shell buttons once.
bindPress(document);

// boot the router.
const root = document.getElementById('view-root');
router.mount(root);
syncNav();