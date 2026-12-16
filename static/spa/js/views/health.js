/* sage spa health view: system status card + problems + refresh.
   ported from the old sage-health.html, rebuilt on the shared motion system. */

import { api } from '../api.js';
import { el } from '../dom.js';
import { stagger, bindPress, press } from '../motion.js';

const STATUS_META = {
  ok: { icon: '\u2713', cls: 'ok', label: 'All systems go' },
  degraded: { icon: '\u26a0', cls: 'warn', label: 'Degraded' },
  error: { icon: '\u2717', cls: 'error', label: 'Problems detected' },
  checking: { icon: '\u2026', cls: 'warn', label: 'Checking\u2026' },
};

function healthRow(label, value, valueCls = '') {
  return el('div', { class: 'health_row' }, [
    el('span', { class: 'health_label' }, [label]),
    el('span', { class: `health_value ${valueCls}`.trim(), text: value }),
  ]);
}

function alertCard(iconCls, icon, title, items) {
  return el('div', { class: 'health_card' }, [
    el('div', { class: 'health_overall', style: 'border-bottom:none;padding-bottom:var(--space-2);margin-bottom:0;' }, [
      el('div', { class: `health_icon ${iconCls}`, text: icon }),
      el('div', { class: 'health_overall_text' }, [
        el('div', { class: 'health_overall_title', text: title }),
      ]),
    ]),
    ...items.map((t) => el('div', { class: 'dependency_error', text: t })),
  ]);
}

function cardsFrom(data) {
  const meta = STATUS_META[data.status] || { icon: '\u2026', cls: 'warn', label: data.status || 'unknown' };
  const endpoint = data.endpoint_reachable === true
    ? { text: 'Yes', cls: 'ok' }
    : data.endpoint_reachable === false
      ? { text: 'No', cls: 'error' }
      : { text: 'Unknown', cls: 'warn' };
  const modelCls = data.model_configured ? 'ok' : 'error';

  const card = el('div', { class: 'health_card' }, [
    el('div', { class: 'health_overall' }, [
      el('div', { class: `health_icon ${meta.cls}`, text: meta.icon }),
      el('div', { class: 'health_overall_text' }, [
        el('div', { class: 'health_overall_title', text: 'Overall Status' }),
        el('div', { class: 'field_help', text: meta.label }),
      ]),
      el('span', { class: `status_badge ${meta.cls}`, text: data.status || '\u2014' }),
    ]),
    el('div', { class: 'health_row' }, [
      el('span', { class: 'health_label' }, [el('span', { class: `health_dot ${modelCls}` }), 'Model Configured']),
      el('span', { class: `health_value ${modelCls}`, text: data.model_configured ? 'Yes' : 'No' }),
    ]),
    el('div', { class: 'health_row' }, [
      el('span', { class: 'health_label' }, [el('span', { class: `health_dot ${endpoint.cls}` }), 'Endpoint Reachable']),
      el('span', { class: `health_value ${endpoint.cls}`, text: endpoint.text }),
    ]),
    healthRow('Checked At', data.checked_at ? new Date(data.checked_at).toLocaleString() : '\u2014'),
  ]);

  // problems (config issues like a missing API_KEY) are the actionable part.
  // returned as SIBLING cards (not nested) so the stagger treats each as its
  // own item and they rise in sequence with the status card.
  const cards = [card];
  if (Array.isArray(data.problems) && data.problems.length) {
    cards.push(alertCard('warn', '\u26a0', 'Problems', data.problems));
  }
  if (Array.isArray(data.dependency_errors) && data.dependency_errors.length) {
    cards.push(alertCard('error', '\u26a0', 'Dependency Errors', data.dependency_errors));
  }
  return cards;
}

export default function mount(root, ctx) {
  let alive = true; // guards against a late fetch resolving after navigation

  const refreshBtn = el('button', { class: 'btn btn_ghost', id: 'refresh-btn', type: 'button', text: 'Refresh' });
  const header = el('div', { class: 'page_header' }, [
    el('h1', { class: 'page_title', text: 'System Health' }),
    refreshBtn,
  ]);
  const body = el('div', { class: 'page_inner', id: 'health-body' }, [
    el('div', { class: 'loading_note', text: 'Checking system health\u2026' }),
  ]);
  const page = el('div', { class: 'page' }, [el('div', { class: 'page_inner' }, [header, body])]);
  root.appendChild(page);

  press(refreshBtn);

  async function load() {
    refreshBtn.disabled = true;
    const orig = refreshBtn.textContent;
    refreshBtn.textContent = 'Refreshing\u2026';
    try {
      const data = await api.get('/health');
      if (!alive) return;
      body.innerHTML = '';
      const cards = cardsFrom(data);
      cards.forEach((c) => body.appendChild(c));
      stagger(cards, { step: 60 });
    } catch (e) {
      if (!alive) return;
      body.innerHTML = '';
      body.appendChild(
        el('div', { class: 'health_card' }, [
          el('div', { class: 'health_overall' }, [
            el('div', { class: 'health_icon error', text: '\u2717' }),
            el('div', { class: 'health_overall_text' }, [
              el('div', { class: 'health_overall_title', text: 'Connection Failed' }),
            ]),
            el('span', { class: 'status_badge error', text: 'offline' }),
          ]),
          el('div', { class: 'health_row' }, [
            el('span', { class: 'health_value error', text: 'Could not reach the Sage server. Is it running?' }),
          ]),
        ]),
      );
    } finally {
      if (alive) {
        refreshBtn.disabled = false;
        refreshBtn.textContent = orig;
      }
    }
  }

  refreshBtn.addEventListener('click', load);
  bindPress(page);
  load();

  return () => { alive = false; };
}