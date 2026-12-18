---
title: Setup
---
# Setup

Docker anywhere. Four steps:

```mermaid
flowchart LR
    A["1 · install Docker + Compose"] --> B["2 · cp .env.example .env<br/>set MODEL + API_URL"]
    B --> C["3 · docker compose up -d"]
    C --> D["4 · open http://localhost:PORT"]
```

Any OpenAI-compatible endpoint works; `.env.example` defaults target a local Ollama container on the compose network:

| Endpoint | `API_URL` |
| --- | --- |
| Local Ollama container | `http://ollama:11434` |
| Ollama cloud | `https://ollama.com/v1` |
| Any other | your base URL |

Persistence is one bind mount: `./data:/data` holds SQLite, uploads, and watch state. LAN access = open `PORT` in the firewall; remote = Tailscale to the host IP. Set `SAGE_PASSWORD` before exposing anything (see [[security|Security]]). Full variable list: [[environment|Environment variables]].

## See also
- [[index|Sage]]
- [[environment|Environment variables]]