/* sage spa sessions view. placeholder: the full port lands in a later phase.
   the shell boots cleanly and the route is reachable while the rest is built. */

import { el } from '../dom.js';
import { enter } from '../motion.js';

export default function mount(root, ctx) {
  const wrap = el('div', { style: 'flex:1;display:flex;flex-direction:column;align-items:center;justify-content:center;padding:var(--space-8);text-align:center;gap:var(--space-3);' }, [
    el('h1', { style: 'font-family:var(--font-display);font-size:28px;font-weight:500;letter-spacing:-0.02em;', text: 'Sessions' }),
    el('p', { style: 'color:var(--muted);font-size:14px;max-width:420px;', text: 'This view is being rebuilt in the new shell. The full implementation lands in a later phase.' }),
  ]);
  enter(wrap);
  root.appendChild(wrap);
  return () => {};
}
