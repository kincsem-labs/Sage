/* spa bootstrap. wires the shell chrome (sidebar, sections, active nav) and
   registers routes. views are lazy-loaded so first paint stays fast. */

import * as router from './router.js';
import { stagger, bindPress } from './motion.js';

// route table. each loader returns a module whose default is a view function
// (mountEl, ctx) => cleanup.
router.register('/', () => import('./views/home.js'));
router.register('/workspace', () => import('./views/workspace.js'));
router.register('/library', () => import('./views/library.js'));
router.register('/sessions', () => import('./views/sessions.js'));
router.register('/settings', () => import('./views/settings.js'));
router.register('/health', () => import('./views/health.js'));

// sidebar section collapse.
document.querySelectorAll('.sidebar__header').forEach((header) => {
  header.addEventListener('click', () => {
    header.closest('.sidebar__section').classList.toggle('open');
  });
});

// sidebar collapse / mobile backdrop. transform-only, never width.
const sidebar = document.getElementById('sidebar');
const backdrop = document.getElementById('sidebar-backdrop');
const menuBtn = document.getElementById('menu-btn');
const mobileQuery = window.matchMedia('(max-width: 860px)');

function reconcileSidebar() {
  if (!sidebar || !backdrop) return;
  // desktop starts open; mobile starts collapsed so the launchpad is clean.
  if (mobileQuery.matches) {
    sidebar.classList.add('collapsed');
    backdrop.classList.remove('open');
  }
}
function closeSidebar() {
  sidebar?.classList.add('collapsed');
  backdrop?.classList.remove('open');
}
function toggleSidebar() {
  const collapsed = sidebar.classList.toggle('collapsed');
  if (mobileQuery.matches) backdrop.classList.toggle('open', !collapsed);
}
menuBtn?.addEventListener('click', toggleSidebar);
backdrop?.addEventListener('click', closeSidebar);
mobileQuery.addEventListener('change', reconcileSidebar);
reconcileSidebar();

// highlight the nav item matching the current hash, and re-run entrance motion
// on the sidebar so it feels connected when you land somewhere new.
function syncNav() {
  const hash = window.location.hash.replace(/^#/, '') || '/';
  document.querySelectorAll('.sidebar__item').forEach((item) => {
    const href = (item.getAttribute('href') || '').replace(/^#/, '');
    // a workspace session link should stay active for any /workspace route
    const active = href && (hash === href || (href.startsWith('/workspace') && hash.startsWith('/workspace')));
    item.classList.toggle('active', !!active);
  });
}
window.addEventListener('hashchange', () => {
  syncNav();
  // close the mobile drawer after picking a destination
  if (mobileQuery.matches) closeSidebar();
});

// shell sidebar controller. views (e.g. workspace) import these to fold the
// global nav away when they render their own context panel, and restore it on
// teardown. exported so a lazy-loaded view can reach the live shell without a
// circular module graph (app.js is fully evaluated before any view loads).
export function collapseShellSidebar() {
  if (!sidebar) return;
  sidebar.classList.add('collapsed');
  backdrop?.classList.remove('open');
}
export function restoreShellSidebar() {
  if (!sidebar) return;
  if (mobileQuery.matches) sidebar.classList.add('collapsed');
  else sidebar.classList.remove('collapsed');
  backdrop?.classList.remove('open');
}

// micro press feedback on shell buttons once.
bindPress(document);

// boot the router.
const root = document.getElementById('view-root');
router.mount(root);
syncNav();
stagger(document.querySelectorAll('.sidebar__item'), { step: 30 });
