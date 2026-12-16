/* shared dom + render helpers. ported from the old index.js/workspace.js so the
   spa keeps the exact same markdown, sanitization, and citation behavior. */

// markdown renderer. marked is loaded globally from the cdn in index.html.
export function renderMd(text) {
  if (!window.marked) return escapeHtml(text);
  return window.marked.parse(text, { breaks: true, gfm: true });
}

// escape a string for safe html interpolation.
export function escapeHtml(value) {
  const div = document.createElement('div');
  div.textContent = value == null ? '' : String(value);
  return div.innerHTML;
}

// allowlist sanitizer for model-produced html. verbatim port of the old
// workspace sanitize_html: attribute allowlist (not denylist), url scheme check
// on the whitespace-compacted value so "java\tscript:" can't slip past, and
// unknown tags replaced by their text rather than unwrapped.
const ALLOWED_TAGS = new Set([
  'A', 'ABBR', 'B', 'BLOCKQUOTE', 'BR', 'CODE', 'DEL', 'EM', 'H1', 'H2', 'H3',
  'H4', 'H5', 'H6', 'HR', 'I', 'IMG', 'KBD', 'LI', 'OL', 'P', 'PRE', 'S',
  'STRONG', 'SUB', 'SUP', 'TABLE', 'TBODY', 'TD', 'TFOOT', 'TH', 'THEAD',
  'TR', 'UL',
]);
const ALLOWED_ATTRS = new Set([
  'alt', 'class', 'height', 'href', 'rel', 'target', 'title', 'width', 'src',
]);

export function sanitizeHtml(html) {
  const template = document.createElement('template');
  template.innerHTML = html;
  [...template.content.querySelectorAll('*')].forEach((node) => {
    if (!ALLOWED_TAGS.has(node.tagName)) {
      node.replaceWith(document.createTextNode(node.textContent || ''));
      return;
    }
    [...node.attributes].forEach((attribute) => {
      const name = attribute.name.toLowerCase();
      const value = attribute.value.trim().toLowerCase();
      // browsers strip tabs/newlines when resolving urls, so the scheme check
      // must run on the value with ALL whitespace removed or "java\tscript:"
      // slips through
      const compact = value.replace(/\s+/g, '');
      const allowed = ALLOWED_ATTRS.has(name);
      if (
        !allowed ||
        name.startsWith('on') ||
        name === 'style' ||
        ((name === 'href' || name === 'src') &&
          (compact.startsWith('javascript:') || compact.startsWith('data:')))
      ) {
        node.removeAttribute(attribute.name);
      }
    });
    if (node.tagName === 'A' && (node.getAttribute('target') || '').toLowerCase() === '_blank') {
      node.setAttribute('rel', 'noopener noreferrer');
    }
  });
  return template.innerHTML;
}

// convert inline [cit:N] markers into placeholder tokens, return cleaned text +
// a chip builder so citations render as buttons, never raw tags.
export function renderInlineCitations(text) {
  const chips = [];
  const out = String(text || '').replace(/\[cit:(\d+)\]/gi, (_m, id) => {
    const token = `@@CIT${chips.length}@@`;
    chips.push(id);
    return token;
  });
  return { out, chips };
}

// render markdown then sanitize, the standard path for assistant prose.
export function renderSafe(text) {
  return sanitizeHtml(renderMd(text));
}

// create an element with tag, props, and children in one call.
export function el(tag, props = {}, children = []) {
  const node = document.createElement(tag);
  for (const [key, value] of Object.entries(props)) {
    if (key === 'class') node.className = value;
    else if (key === 'html') node.innerHTML = value;
    else if (key === 'text') node.textContent = value;
    else if (key.startsWith('on') && typeof value === 'function') {
      node.addEventListener(key.slice(2).toLowerCase(), value);
    } else if (key === 'dataset') Object.assign(node.dataset, value);
    else node.setAttribute(key, value);
  }
  (Array.isArray(children) ? children : [children]).forEach((child) => {
    if (child == null) return;
    node.appendChild(typeof child === 'string' ? document.createTextNode(child) : child);
  });
  return node;
}
