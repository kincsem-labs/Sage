/* thin api client. one place for fetch, error shape, and the sse turn stream.
   keeps views from each re-implementing fetch boilerplate. */

const BASE = '/api';

async function request(method, path, body, opts = {}) {
  const headers = { ...(opts.headers || {}) };
  let payload;
  if (body !== undefined) {
    headers['Content-Type'] = 'application/json';
    payload = JSON.stringify(body);
  }
  const res = await fetch(`${BASE}${path}`, { method, headers, body: payload, ...opts });
  if (!res.ok) {
    let detail = res.statusText;
    try { const j = await res.json(); detail = j.detail || j.message || detail; } catch (_) {}
    const err = new Error(detail);
    err.status = res.status;
    throw err;
  }
  if (res.status === 204) return null;
  const ct = res.headers.get('content-type') || '';
  return ct.includes('json') ? res.json() : res.text();
}

export const api = {
  get: (path, opts) => request('GET', path, undefined, opts),
  post: (path, body, opts) => request('POST', path, body, opts),
  patch: (path, body, opts) => request('PATCH', path, body, opts),
  delete: (path, opts) => request('DELETE', path, undefined, opts),

  // multipart upload (library page). returns the parsed json records.
  async upload(path, formData) {
    const res = await fetch(`${BASE}${path}`, { method: 'POST', body: formData });
    if (!res.ok) {
      let detail = res.statusText;
      try { const j = await res.json(); detail = j.detail || detail; } catch (_) {}
      throw new Error(detail);
    }
    return res.json();
  },

  // sse turn stream. yields parsed events; aborts via the returned controller.
  // mirrors the old workspace reader exactly: 45s inactivity watchdog against
  // 15s server heartbeats, abort the fetch so the server cancels too.
  async *turn(sessionId, body, { signal } = {}) {
    const ctrl = new AbortController();
    const onOuterAbort = () => ctrl.abort();
    if (signal) signal.addEventListener('abort', onOuterAbort);

    let res;
    try {
      res = await fetch(`${BASE}/sessions/${sessionId}/turns`, {
        method: 'POST',
        headers: { 'Content-Type': 'application/json' },
        body: JSON.stringify(body),
        signal: ctrl.signal,
      });
    } finally {
      if (signal) signal.removeEventListener('abort', onOuterAbort);
    }
    if (!res.ok || !res.body) {
      throw new Error(`turn request failed: ${res.status}`);
    }

    const reader = res.body.getReader();
    const decoder = new TextDecoder();
    let buf = '';
    let lastActivity = Date.now();

    // watchdog: the server pings every 15s; if nothing arrives for 45s the
    // connection is half-open and we abort rather than hang forever.
    const watchdog = setInterval(() => {
      if (Date.now() - lastActivity > 45000) {
        const e = new Error('WatchdogAbort');
        e.name = 'WatchdogAbort';
        ctrl.abort();
        reader.cancel(e).catch(() => {});
      }
    }, 5000);

    try {
      while (true) {
        const { done, value } = await reader.read();
        if (done) break;
        lastActivity = Date.now();
        buf += decoder.decode(value, { stream: true });
        const lines = buf.split('\n');
        buf = lines.pop();
        for (const line of lines) {
          if (line.startsWith('data: ')) {
            try { yield JSON.parse(line.slice(6)); } catch (_) { /* partial */ }
          }
          // ": ping" heartbeat lines are ignored by the data: filter
        }
      }
      if (buf.trim() && buf.startsWith('data: ')) {
        try { yield JSON.parse(buf.slice(6)); } catch (_) {}
      }
    } finally {
      clearInterval(watchdog);
      try { reader.cancel(); } catch (_) {}
    }
  },
};

// uuid for client_msg_id dedupe. same shape as the old client so replay logic
// on the server is unchanged.
export function clientMsgId() {
  const c = globalThis.crypto;
  if (c?.randomUUID) return c.randomUUID();
  const bytes = new Uint8Array(16);
  if (c?.getRandomValues) { try { c.getRandomValues(bytes); } catch (_) {} }
  const now = Date.now();
  for (let i = 0; i < bytes.length; i++) {
    bytes[i] = ((Math.random() * 256) | 0) ^ ((now >>> ((i % 4) * 8)) & 255);
  }
  bytes[6] = (bytes[6] & 15) | 64;
  bytes[8] = (bytes[8] & 63) | 128;
  return [...bytes].map((b, i) => `${b.toString(16).padStart(2, '0')}${[3, 5, 7, 9].includes(i) ? '-' : ''}`).join('').slice(0, 36);
}
