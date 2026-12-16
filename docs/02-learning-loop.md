---
title: How Sage teaches
---
# How Sage teaches

One arc: probe what you know, teach it, check what stuck, re-teach the gaps.

```mermaid
flowchart TB
    subgraph S0["Session start"]
        A["Welcome · 'teach me X'"] --> B["Diagnostic probe, adaptive questions + 'I don't know' option"]
        B --> C{"Graded on your answer (and whether you said you don't know)"}
        C -->|"strong recall"| D["Strength profile: high"]
        C -->|"weak / unsure"| D["Strength profile: low"]
    end
    subgraph S1["Planning"]
        D --> E["Build dependency-ordered plan of topics"]
        E --> F["Plan shown for approval"]
    end
    subgraph S2["Teaching loop"]
        F --> G["Teach topic. streaming prose, grounded in your files, sources cited"]
        G --> H{"You ask a question?"}
        H -->|"yes"| I["Answer in context, re-anchor the point"] --> G
        H -->|"no"| CK{"Mid-lesson check question, grounded on the topic just taught"}
        CK -->|"correct"| J["Next topic in plan"]
        CK -->|"wrong / unsure"| R["Remediate: re-teach the same node, then re-check"] --> CK
        J -->|"topics remain"| G
        J -->|"no topics left"| K["Comprehensive final quiz"]
    end
    subgraph S3["Final quiz & resolve"]
        K --> L["Re-asks the probe questions + fresh questions spanning every node · deduplicated so nothing repeats"]
        L --> M{"Quiz graded against the pass bar"}
        M -->|"mastered"| N["Session complete · summary + history"]
        M -->|"gaps remain"| O["Re-teach just the missed points"] --> L
    end
    style S0 fill:#191724,stroke:#9ccfd8
    style S1 fill:#191724,stroke:#9ccfd8
    style S2 fill:#191724,stroke:#9ccfd8
    style S3 fill:#191724,stroke:#9ccfd8
```

- **Probe**. a few questions to gauge what you already know.
- **Teach**. clear streaming prose grounded in your files; ask questions anytime. When an idea is spatial, geometric, or a contrast between cases, Sage can draw a teaching figure (vector diagrams, labeled sketches, comparison panels) that renders inline in the chat, styled to match the app.
- **Checks**. mid-lesson check questions are grounded in the topic just taught (retrieval keys on the current plan node, and questions are required to target it alone) and are content-based multiple choice: yes/no, true/false, and "is this correct?" templates are barred at the generation prompt.
- **Final quiz**. the probe questions plus fresh ones spanning every topic, never repeated.
- **Complete**. on a pass it summarizes; on a miss it re-teaches just those points and re-quizzes.
- **Review**. spaced-repetition cards graded on the FSRS forgetting schedule; Sage offers a review when cards are due and can be prompted to run it any time.

## Modes

- **Normal** (default). your files as primary context, plus general knowledge and the web-search tool.
- **Strict**. teaches from your uploaded PDF: the plan mirrors the document's own sections, content and quiz stay in it, web search is off.

Toggle the mode with the button above the reply box (see [[ui|Using the web UI]]).

## See also
- [[index|Sage]]
- [[ui|Using the web UI]]
- [[08-latex-notes|LaTeX notes]]