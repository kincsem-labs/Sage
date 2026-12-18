---
title: Security
---
# Security

**Fail closed on auth.** Sage refuses to boot when `SAGE_PASSWORD` is empty or unset instead of serving the full API unauthenticated. One opt-out exists for unreachable dev machines: `SAGE_ALLOW_NO_AUTH=true` boots with no gate and logs a loud warning; never use it on a host others can reach. With a password set, every page and endpoint sits behind login:

```mermaid
flowchart LR
    U[Visitor] -->|GET /login| L[Login page]
    L -->|correct password| C["HttpOnly cookie<br/>token = HMAC-SHA256(password, 'sage-auth')"]
    C --> A[Web app + API unlocked]
    L -.->|"wrong password"| X["401 · counter++"]
    X -.->|"5 failures in 60 s"| T["429 throttle"]
```

## Controls × mechanisms

Every line below is enforced in code, not convention:

| Control | Mechanism |
| --- | --- |
| Login throttle | Per-client sliding window: ≥5 failures in 60 s → HTTP 429; success clears the counter |
| Cookie comparison | Constant-time (`compare_digest`); duplicate `Cookie` headers are all evaluated, not just the last |
| Response sniffing | `X-Content-Type-Options: nosniff` on every response |
| Upload MIME | Always derived from the extension allowlist; client-supplied `Content-Type` ignored, so a `.txt` can't serve as `text/html` |
| Upload size cap | Declared part size rejected up front, then the stream is capped incrementally → oversized files 413 before full buffering |
| Library quota | Per-file `MAX_UPLOAD_MB` and total `MAX_TOTAL_MB`, checked on save |
| Secrets | `API_KEY` and SearXNG stay server-side; nothing key-shaped reaches the browser |
| Watch folders | The watch API reads only paths inside configured `SAGE_WATCH_DIRS` bases (resolved-prefix containment check) |
| Untrusted study files | Passed to the model inside `[DOC]` blocks, treated as data, never instructions |
| Model figures | Sanitized twice: server strips CSS `@import` and external `url(...)` (internal `url(#id)` kept); browser applies an SVG/HTML tag allowlist, drops scripts/event handlers/external refs, and re-checks URL schemes after stripping tabs/newlines (`java\tscript:` can't sneak through); fixed pixel sizing is neutralized so figures scale to the chat column |
| Link hygiene | `target="_blank"` links always get `rel="noopener noreferrer"` |

## See also
- [[index|Sage]]
- [[environment|Environment]]
- [[setup|Setup]]