---
title: Security
---
# Security

**Fail closed on auth.** Sage refuses to boot when `SAGE_PASSWORD` is empty or
unset: startup raises an error telling you to set one, instead of silently
serving the full API (including `/api/update`) unauthenticated on whatever
bind address the deploy picked. There is exactly one opt-out, for development
machines that are not reachable from a network: setting `SAGE_ALLOW_NO_AUTH=true`
starts the app with no gate and logs a loud warning at boot. Never enable it on
a host others can reach. With a real password set, the web UI and API are gated
behind a login screen until the password matches. See [[environment|Environment]]
and [[setup|Setup]].

```mermaid
flowchart LR
    U[Visitor] -->|GET /login| L[Login page]
    L -->|correct password| C[HttpOnly cookie set]
    C --> A[Web app + API unlocked]
    L -.->|wrong password| X[401 · try again]
```

- Every response carries `X-Content-Type-Options: nosniff`, so a file served
  inline can never be reinterpreted as a different content type by the browser.
- Uploaded files keep the mime derived from their extension; a client-supplied
  `Content-Type` is ignored, so a `.txt` can't be served as `text/html`.
- The API key stays server-side, never sent to the browser.
- SearXNG, when configured, is queried server-side only.
- The watch API reads only folders inside the configured `SAGE_WATCH_DIRS` bases.
- Study files are untrusted data passed to the model inside `[DOC]` blocks; treated as data, not instructions.
- Model-generated teaching figures are fragments from our own prompt pipeline, still sanitized before render: an SVG/HTML tag allowlist strips scripts, event handlers, and external references; CSS `@import` and network `url(...)` beacons are stripped server-side and again in the browser (internal `url(#id)` SVG references are kept); fixed pixel sizing is neutralized so the figure scales to the chat column.
- Login attempts are throttled per client (5 failures in 60 seconds → HTTP 429); a successful login clears the counter. The auth cookie is compared in constant time, and duplicate `Cookie` request headers are all evaluated, not just the last.
- Uploads are streamed with a per-file cap: the declared part size is rejected up front and the stream read is capped incrementally, so an oversized upload can never be fully buffered in memory before the 413 fires.
- Sanitized HTML runs its `javascript:`/`data:` scheme check on the URL with all whitespace removed (browsers strip tabs/newlines when resolving URLs), and `target="_blank"` links always get `rel="noopener noreferrer"`.

## See also
- [[index|Sage]]