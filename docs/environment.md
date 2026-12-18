---
title: Environment variables
---
# Environment variables

Set in `.env` (copy `.env.example`). Empty keys, placeholders, and a blank `MODEL` surface in `/api/health`.

## Endpoint

| Variable | Default | Purpose |
| --- | --- | --- |
| `API_URL` | `http://ollama:11434` (compose) | OpenAI-compatible base; trailing `/` trimmed, bare `https://ollama.com` gains `/v1` |
| `API_KEY` | `local` (`.env.example`) | Stays server-side; empty or placeholder is flagged in `/api/health` |
| `MODEL` | *(required)* | Model name served by the endpoint |
| `SEARXNG_URL` | *(none)* | SearXNG base URL for web-search grounding |

## Access

| Variable | Default | Purpose |
| --- | --- | --- |
| `SAGE_PASSWORD` | *(none)* | Login-gate password; boot fails closed without it (see [[security\|Security]]) |
| `SAGE_ALLOW_NO_AUTH` | `false` | Dev-only opt-out of the gate; logs a loud warning. Never on a reachable host |
| `HOST` / `PORT` | `0.0.0.0` / `8000` | Bind address; compose maps `${PORT:-8000}` |
| `DATA_DIR` | `~/.local/share/sage` | SQLite DB + uploads; container forces `/data` |

## Limits & retrieval

| Variable | Default | Purpose |
| --- | --- | --- |
| `MAX_UPLOAD_MB` / `MAX_TOTAL_MB` | `30` / `500` | Per-file / library caps; over cap → `413` |
| `CHUNK_CHARS` / `CHUNK_OVERLAP` | `1500` / `200` | Chunk window size / overlap |
| `CONTEXT_CHUNK_BUDGET` | `8` | Max chunks sent to the model per turn |

With $C$ = `CHUNK_CHARS`, $o$ = `CHUNK_OVERLAP` (clamped to $C-1$), and $L$ = extracted text length, each unit splits into roughly

$$n \approx \left\lceil \frac{L}{C - o} \right\rceil \text{ windows of} \le C \text{ chars},$$

window ends snapping to the nearest line or paragraph break within $\pm\max(1, \lfloor 0.2\,C \rfloor)$ characters. Defaults give stride $C - o = 1300$; each turn injects at most $B$ = `CONTEXT_CHUNK_BUDGET` chunks from the session's files.

## Runtime

| Variable | Default | Purpose |
| --- | --- | --- |
| `OLLAMA_NUM_CTX` | `16384` | Context window in tokens; lower it to fit a small GPU (<8 GB VRAM) |
| `SAGE_LIGHTWEIGHT` | `false` | `true` swaps in a slim small-model prompt + trimmed tool schemas for ≤8B models |
| `SAGE_ARTIFACT_TIMEOUT` | `360` | Wall-clock seconds per structured artifact generation; overrun ends the request retryable (`generation_timeout`); `0` disables |
| `SAGE_WATCH_DIRS` | *(none)* | JSON array of note folders to auto-scan |
| `SAGE_WATCH_SCAN_SECONDS` | `300` | Seconds between watch scans |

## See also
- [[index|Sage]]
- [[setup|Setup]]