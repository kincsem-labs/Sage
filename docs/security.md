---
title: Security
---
# Security

**Trusted network only.** By default Sage has no authentication; anyone who can
reach the port can use it. Set `SAGE_PASSWORD` (in `.env` or the container
environment) to require a simple password before the app opens: the web UI and
API are gated behind a login screen until the password matches. See
[[environment|Environment]] and [[setup|Setup]].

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
- Model-generated teaching figures are fragments from our own prompt pipeline, still sanitized before render: an SVG/HTML tag allowlist strips scripts, event handlers, and external references; fixed pixel sizing is neutralized so the figure scales to the chat column.

## See also
- [[index|Sage]]