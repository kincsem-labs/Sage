# Sage

A local-first AI tutor that probes what you know, teaches from your own files, and re-teaches what didn't stick.

![The Sage home screen, its ordered-dither wallpaper animating in](media/home.gif)

## Summary

Sage is a local-first web app that works as a personal AI tutor. Attach study files (PDF, DOCX, PPTX, Markdown, LaTeX, text) or point it at a notes folder it watches on its own. Sage chunks them, probes what you already know, builds a learning plan, teaches each topic, and runs a final quiz, re-teaching whatever did not stick.

Everything runs through a grounded, streaming chat that cites the exact excerpts it used. A Python 3.11 FastAPI service serves the static UI alongside JSON and SSE endpoints and talks to an Ollama endpoint (any model, set via `MODEL`). Web search via SearXNG is optional, turned on with `SEARXNG_URL`. All state lives in SQLite plus files under `DATA_DIR` (default `~/.local/share/sage`), with uploads stored outside any served path.

It is under active development, so expect rough edges and occasional breaking changes.

## Project structure

```
app/            FastAPI service: API routers, services, LLM client, SQLite layer
static/         web UI served from /
docs/           documentation pages (Quartz source)
docs/img/       images used by the docs
tests/          pytest suite
tools/          repo hygiene, smoke-chat, and mermaid validation scripts
docs-site/      Quartz build tooling for GitHub Pages
```

## Architecture

### System architecture

```mermaid
flowchart LR
    CLIENT["Browser / API client"] -->|"GET / serves static UI<br/>JSON + SSE endpoints"| API
    B["LLM endpoint<br/>host from API_URL · model from MODEL"]
    SEARXNG["SearXNG<br/>URL from SEARXNG_URL"]

    subgraph APP["Sage. FastAPI service · uvicorn app.main:app"]
        MAIN["app/main.py<br/>create_app · init_db · 14 routers"]
        UI["static/<br/>index · workspace · library<br/>sessions · settings · health · login"]
        API["app/api/<br/>14 routers: sessions · chat · outputs<br/>learning · plans · teach · files · ..."]
        DEPS["app/api/deps.py<br/>require_configured<br/>API_KEY / API_URL validation"]
        SVC["app/services/<br/>sessions · files · chunking · retrieval<br/>learning · plans · teach · review<br/>mastery · structured_outputs · watcher"]
        WATCH["app/services/watcher.py<br/>watcher_loop · scan_once · sync_watch_sources"]
        DB[("SQLite<br/>DATA_DIR/sage.db · 13 tables")]
        UP["uploads on disk<br/>DATA_DIR/uploads · outside served paths"]
        LLM["app/llm/client/<br/>SageOllamaClient · ollama AsyncClient<br/>stream_chat · cancel_inflight<br/>inflight registry · leak guard"]
        STRUCT["app/llm/structured_outputs.py + app/services/structured_outputs.py<br/>chat/mermaid/todo/quiz/teach/latex/figure<br/>strict envelopes · repair attempt"]
        MERMAID["mermaid.py + tools/validate_mermaid.mjs<br/>mermaid.parse syntax validation"]
        WEBSEARCH["app/services/web_search.py<br/>SearXNG client · httpx GET /search"]
    end
    NOTES["Notes folders<br/>SAGE_WATCH_DIRS · .tex/.md files<br/>scanned every interval"]

    API --> MAIN
    MAIN -->|"root and static assets"| UI
    API --> DEPS
    API --> SVC
    API --> STRUCT
    STRUCT --> MERMAID
    STRUCT --> LLM
    STRUCT -.-> WEBSEARCH
    SVC --> DB
    SVC --> UP
    SVC --> LLM
    SVC -.-> WEBSEARCH
    WEBSEARCH -.->|"httpx GET /search?q=&format=json"| SEARXNG
    WATCH --> NOTES
    WATCH --> DB
    WATCH --> SVC
    LLM -->|"ollama SDK"| B
```

### Session state machine

Phases live in `app/services/sessions/session.py` (`PHASES` has eight entries: setup, probe, plan, teach, check, remediate, final_quiz, complete). The server owns progression; the endpoints that drive each transition come from `app/api/`.

```mermaid
stateDiagram-v2
    [*] --> setup: POST /api/sessions (create)
    setup --> probe: POST /api/sessions/{id}/probe
    probe --> plan: POST /api/sessions/{id}/plan
    plan --> teach: POST /api/sessions/{id}/plan/approve
    teach --> check: POST /api/sessions/{id}/check
    check --> remediate: POST /api/sessions/{id}/quiz/{qid}/answer (incorrect / idk)
    remediate --> teach: POST /api/sessions/{id}/continue
    check --> teach: POST /api/sessions/{id}/quiz/{qid}/answer (correct)
    check --> plan: POST /api/sessions/{id}/quiz/{qid}/skip
    teach --> final_quiz: last node checked correct
    final_quiz --> complete: verdict pass (fraction >= 0.7)
    final_quiz --> remediate: verdict fail
    teach --> complete: POST /api/sessions/{id}/advance (no pending nodes) · /complete
    complete --> [*]
```

### Where the detail lives

The two big sequence diagrams (SSE streaming chat, structured outputs) and the SQLite ER diagram moved into [docs/architecture.md](docs/architecture.md).

| topic | page |
| --- | --- |
| SSE chat stream, structured outputs, SQLite schema | [architecture](docs/architecture.md) |
| the teaching arc: probe, plan, teach, quiz, re-teach | [how Sage teaches](docs/learning-loop.md) |
| LaTeX notes folders, pairing, notes quiz | [latex notes](docs/latex-notes.md) |
| setup & deployment | [setup](docs/setup.md) |
| environment variables | [environment](docs/environment.md) |
| the web UI | [ui](docs/ui.md) |
| security & the password gate | [security](docs/security.md) |

## Testing

```
python3.11 -m venv .venv
source .venv/bin/activate
pip install -r requirements-dev.txt
python -m pytest -q
```

`requirements-dev.txt` is the runtime pins plus pytest; CI runs the same
`python -m pytest -q` on Python 3.11 (.github/workflows/tests.yml).

## Contributing

Branch off main, push, open a pull request; CI runs the test suite on every
PR. Code conventions: snake_case everywhere, files soft-limited to 500-1000
lines.

## License

AGPL-3.0. See LICENSE.