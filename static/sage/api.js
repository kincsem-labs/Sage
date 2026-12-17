/* Sage workspace API transport. Extracted from sage-workspace.html (R-02).
 * Loaded BEFORE the inline app script so callers can use window.apiFetch.
 *
 * Verbatim-move contract: every call keeps the SAME final URL string and the
 * SAME init object the inline code used to build by hand -- this module only
 * owns the '/api' base-prefix join. Do not add normalization, header merging,
 * or error handling here; that would change wire behavior. */

(function () {
  var API_BASE = '/api';

  function apiUrl(path) {
    return API_BASE + path;
  }

  function apiFetch(path, init) {
    return fetch(API_BASE + path, init);
  }

  window.apiUrl = apiUrl;
  window.apiFetch = apiFetch;
})();
