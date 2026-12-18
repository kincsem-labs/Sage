---
title: Using the web UI
---
# Using the web UI

A chat at the port Sage runs on (see [[setup|Setup]]). Start with "teach me X", optionally attaching files.

```mermaid
flowchart TB
    subgraph A0["Start"]
        A["Open the web UI"] --> B["'teach me X' + optional attachments<br/>home page or workspace"]
        B --> C["Session created · probe card appears"]
    end
    subgraph A1["Chat"]
        C --> D["Reply streams as it generates;<br/>sources cited inline when web search is on"]
        D --> E{"Card or prose?"}
        E -->|"question card"| F["Tap an option — typing never required.<br/>'I don't know' always counts as answering"]
        E -->|"follow-up"| G["Type freely; the tutor answers in context"]
        F --> H["Graded card locks: pick marks your choice,<br/>correct answer highlights"]
        G --> D
        H --> D
    end
    subgraph A2["Around the chat"]
        D --> I["Files open in a collapsible side rail;<br/>PDFs render natively"]
        D --> J["Teaching figures draw inline SVG below the text"]
        D --> K["Mastery panel: per-topic confidence bars<br/>+ fading badge in the left sidebar"]
    end
    subgraph A3["Resolve"]
        K -->|"pass"| L["Complete · 'what you learned' summary card<br/>Continue chat, review summary, or start fresh"]
        K -->|"gaps remain"| M["Re-teach missed points, fresh quiz round"] --> D
    end
    style A0 fill:#191724,stroke:#9ccfd8
    style A1 fill:#191724,stroke:#c4a7e7
    style A2 fill:#191724,stroke:#eb6f92
    style A3 fill:#191724,stroke:#f6c177
```

Question cards: content-based multiple choice with an "I don't know" option. Every graded question also schedules a spaced-repetition card behind the scenes ([[02-learning-loop|How Sage teaches]]).

The mode toggle (strict / normal) sits above the reply box on both pages.

## See also
- [[index|Sage]]
- [[security|Security]]