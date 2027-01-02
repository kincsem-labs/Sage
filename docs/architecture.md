---
title: Architecture
description: "The SSE chat stream, structured output generation, and the SQLite data model, in detail."
---
# Architecture

The README carries the two overview diagrams. This page carries the detail:
how a chat turn streams, how structured artifacts get generated and validated,
and what the database actually stores.

## SSE streaming chat

`POST /api/sessions/{id}/turns` streams `meta` → `delta`* → `citation`* →
`title`? → `done` over one SSE response. Deltas arrive as the model produces
them, reasoning surfaces live as `thinking` frames, and a `: ping` heartbeat
fires whenever the stream sits idle for 15 seconds. `POST
/api/sessions/{id}/stop` cancels an inflight generation; `POST
/api/sessions/{id}/retry` replays the last user message under the same
`client_msg_id`. A file-backed session's first teaching turn announces its
auto-title once, so open clients update the header without a refresh.

```mermaid
sequenceDiagram
    autonumber
    participant C as Client
    participant CH as app/api/chat.py
    participant T as SessionService (turn.py)
    participant DB as SQLite
    participant LLM as SageOllamaClient
    participant B as LLM endpoint (API_URL)

    C->>CH: POST /api/sessions/{id}/turns {message, client_msg_id}
    CH->>T: turn(session_id, message, llm)
    T->>DB: save_partial_marker (partial=1)
    T->>T: select_chunks_for_async (context budget, hybrid retrieval)
    T-->>C: SSE meta {chunks, insufficient}
    T->>LLM: stream_chat(build_chat_messages)
    LLM->>B: ollama AsyncClient chat (stream=True)
    loop token deltas
        B-->>LLM: delta
        LLM-->>T: delta
        T-->>C: SSE delta {delta}
    end
    T->>DB: persist_message (partial=0, citations_json)
    T-->>C: SSE citation {chunk_id} (per cited chunk)
    opt first teaching turn of a file-backed session
        T->>LLM: complete_text(title prompt)
        T->>DB: update_title
        T-->>C: SSE title {title}
    end
    T-->>C: SSE done {message_id, client_msg_id, replayed}
    Note over C,T: idle > 15s → heartbeat ": ping"

    alt client stops generation
        C->>CH: POST /api/sessions/{id}/stop
        CH->>LLM: cancel_inflight(session_id)
        LLM-->>T: GenerationCancelled
        T-->>C: SSE error {code: cancelled}
    else provider / upstream failure
        B-->>LLM: ProviderError
        T-->>C: SSE error {code, message, detail, retryable}
    end

    Note over C,CH: POST /api/sessions/{id}/retry replays the last user message with the same client_msg_id
```

`buffered_text` survives only as a fallback channel for turns that shipped no
live delta.

## Structured outputs

`POST /api/sessions/{id}/outputs` generates one artifact per request: `chat`,
`mermaid`, `todo`, `quiz`, `teach`, `latex`, or `figure`. Every response goes
through strict validation with server-owned metadata, and a failed validation
gets one repair attempt before the request errors out. When `SEARXNG_URL` is
set, grounded teach and latex turns pull web results in as `[WEB]` blocks
alongside `[DOC]` excerpts; strict mode stays file-only, and a search failure
falls back to file-only.

The `teach` kind produces a one-step Socratic lesson plus follow-up actions
(continue, ask_question, practice, example, deeper, next_topic); `latex`
produces a standalone snippet and rejects any raw script content.

```mermaid
sequenceDiagram
    autonumber
    participant C as Client
    participant API as app/api/outputs.py
    participant SVC as StructuredOutputService
    participant WS as app/services/web_search.py
    participant SX as SearXNG
    participant LLM as SageOllamaClient
    participant VAL as app/llm/structured_outputs.py<br/>parse_exact_json + validate_output
    participant ENV as Envelope<br/>server-owned metadata

    C->>API: POST /api/sessions/{id}/outputs {output_kind, prompt}
    API->>SVC: generate(session_id, request, llm)
    SVC->>SVC: select_chunks_for (context budget, grounding mode)
    alt grounded and SEARXNG_URL set
        SVC->>WS: search_web(SEARXNG_URL, prompt, max_results)
        WS->>SX: GET /search?q=&format=json&language=en
        SX-->>WS: results[] {title, url, content}
        WS-->>SVC: web_results
        Note over SVC,WS: web results become [WEB] blocks<br/>in build_chat_messages
    else strict mode or no SEARXNG_URL
        Note over SVC: file-only, no web search
    end
    SVC->>LLM: build_chat_messages([DOC] + [WEB]) → complete_json
    LLM-->>SVC: raw JSON text (one value)
    SVC->>VAL: parse_exact_json(text)
    VAL->>VAL: validate_output, kind dispatch
    Note over VAL: chat: non-empty content<br/>mermaid: title+source<br/>todo: title+items<br/>quiz: questions+distinct options<br/>teach: content + latex_blocks + actions<br/>  - duplicate_action_ids rejected<br/>latex: title + latex<br/>  - script_content rejected<br/>figure: self-contained svg, no scripts
    VAL-->>SVC: draft (Chat/Mermaid/Todo/Quiz/Teach/Latex/Figure)
    alt validation fails
        VAL-->>SVC: ModelOutputError {issue_codes}
        SVC->>LLM: repair prompt with issue_codes (attempt 2)
        LLM-->>SVC: retry JSON
        SVC->>VAL: parse + validate again
    end
    SVC->>ENV: _build_content + _envelope<br/>assign ids, citations, validation.attempts
    ENV-->>SVC: output envelope<br/>{content, citations, validation}
    SVC-->>API: envelope
    API-->>C: 200 envelope
    Note over C,API: the envelope persists to generated_outputs,<br/>so GET /sessions/{id}/outputs reads it back
```

## SQLite data model

Schema lives in `app/db.py` (`SCHEMA_VERSION` 7, 13 tables). Sessions
reference files by JSON array in `file_ids_json`; there is no join table.
`mastery_topics` is keyed per session and topic. `preferences` is one global
row. `watch_sources` records the notes folders the watcher scans.

```mermaid
erDiagram
    sessions }o--o{ files : "file_ids_json (no FK)"
    files ||--o{ chunks : "has chunks"
    sessions ||--o{ messages : "has messages"
    sessions ||--o{ plan_nodes : "has plan nodes"
    sessions ||--o{ quiz_questions : "has quiz questions"
    sessions ||--o{ feedback_actions : "has feedback actions"
    sessions ||--o{ review_cards : "has spaced-repetition cards"
    sessions ||--o{ generated_outputs : "has saved artifacts"

    files {
        text id PK
        text display_name
        text storage_name
        text status "pending / ready / partial / failed"
        integer num_chunks
        text sha256 UK
        text paired_file_id "same-stem pair (tex/pdf)"
        text subject "first path segment of watch source"
        text source_path "absolute path on disk"
    }
    chunks {
        text id PK
        text file_id FK
        integer chunk_index
        text text
        text unicode_text "math rendered in unicode"
        text environment "theorem / definition / equation"
        text label "environment label (thm:rolle)"
        integer page
        integer slide
        text section
    }
    sessions {
        text id PK
        text goal
        text title
        text phase "setup / probe / plan / teach / check / remediate / final_quiz / complete"
        text grounding_mode "grounded / strict"
        text file_ids_json "JSON array of file ids"
        integer nodes_since_check
    }
    messages {
        text id PK
        text session_id FK
        text client_msg_id
        text role "user / assistant"
        text content
        text citations_json "JSON array of chunk ids"
        integer partial
    }
    plan_nodes {
        text id PK
        text session_id FK
        text node_key
        text title
        text status "pending / current / done / skipped"
        integer position
        text depends_on_json
        text children_json
    }
    quiz_questions {
        text id PK
        text session_id FK
        text kind "probe / check / notes / final"
        text question
        text options_json
        integer correct_index
        text source_ref "JSON: chunk_id, file_id, file_name, section, environment, label, page"
        text status "pending / answered / skipped"
        text outcome "correct / incorrect / idk"
    }
    feedback_actions {
        text id PK
        text session_id FK
        text question_id
        text action "hint / worked_example / walkthrough / reveal / learner_question"
    }
    review_cards {
        text id PK
        text session_id FK
        text topic
        text kind
        integer state "FSRS state"
        real stability
        real difficulty
        text due
        integer reps
        integer lapses
    }
    mastery_topics {
        text session_id PK
        text topic PK
        text label
        real confidence
        integer observed_count
        integer correct_count
    }
    preferences {
        integer id PK "always 1"
        text depth
        text pacing
        text style
    }
    watch_sources {
        text id PK
        text path UK "watched folder"
        integer enabled
        text last_scan_at
        text last_error "JSON warnings from last scan"
    }
    generated_outputs {
        text id PK
        text session_id FK
        text kind
        text title
        text payload_json
    }
```

## See also
- [[index|Sage]]
- [[learning-loop|How Sage teaches]]
- [[ui|Using the web UI]]