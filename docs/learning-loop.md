---
title: How Sage teaches
---
# How Sage teaches

One arc: probe what you know, teach it, check what stuck, re-teach the gaps. The server owns progression; the model writes teaching prose.

```mermaid
flowchart TB
    subgraph S0["Session start"]
        A["'teach me X'"] --> B["Diagnostic probe<br/>adaptive count + 'I don't know' option"]
        B --> C["Graded → strength profile"]
    end
    subgraph S1["Planning"]
        C --> E["Dependency-ordered plan of topics"]
        E --> F["Shown for approval"]
    end
    subgraph S2["Teaching loop · one node per turn"]
        F --> G["Teach one idea: streaming prose grounded in your files;<br/>inline SVG figure when the idea is spatial"]
        G --> H{"You ask?"}
        H -->|"yes"| I["Answer in context"] --> G
        H -->|"Continue"| CK{"Check card on this node"}
        CK -->|"correct"| J["Advance to next ready node"]
        CK -->|"wrong / unsure"| R["Remediate: re-teach node"] --> CK
        J -->|"nodes remain"| G
        J -->|"none left"| K["Final quiz"]
    end
    subgraph S3["Resolve"]
        K --> L["Probe stems + fresh questions spanning every node, deduplicated"]
        L --> M{"fraction correct ≥ 0.7?"}
        M -->|"pass"| N["Complete · summary + read-only history"]
        M -->|"fail"| O["Re-teach weak topics, re-quiz"] --> K
    end
    style S0 fill:#191724,stroke:#9ccfd8
    style S1 fill:#191724,stroke:#9ccfd8
    style S2 fill:#191724,stroke:#9ccfd8
    style S3 fill:#191724,stroke:#9ccfd8
```

## Question pacing

From the last two graded probe/check outcomes and the topic confidence $c$:

$$n_Q=\begin{cases}3 & \text{stalling: a recent miss, or } c < 0.35\\[2pt] 1 & \text{acing: two fast correct, } c \ge 0.6\\[2pt] 2 & \text{otherwise}\end{cases}$$

"Fast" means retrieval time $t \le 8\,\mathrm{s}$; slower answers are effortful recall and count as weaker signals.

## Mastery accounting

Per topic, per session, confidence is a Laplace-smoothed hit rate:

$$c=\frac{\text{correct}+1}{\text{observed}+2}$$

`observed` also absorbs implicit evidence: every event below adds one hidden observation.

| Event | Extra observed | Bookkeeping |
| --- | --- | --- |
| Slow answer, correct or wrong ($t > 8\,\mathrm{s}$) | +1 | effortful retrieval downgrades raw outcome |
| Overconfident miss (rated *confident*/*know*, then wrong or *don't know*) | +1 | `overconfident_count` |
| Guess lands correct | +0 | `underconfident_count` only |

## Spaced repetition

Every graded question registers or reschedules an FSRS card scoped to the session:

- Outcome → rating: `correct` → **Good** (schedule out); `incorrect` / *don't know* → **Again** (back soon). Each answer bumps `reps`; misses also bump `lapses`.
- First-time slow-correct cards get scaled-down initial stability: $S_0 \leftarrow \max(0.6\,S_0,\; 1\ \text{day})$, so they return sooner.
- A card is due when $\text{due} \le \text{now} + 2\ \text{min}$ (grace covers short Again intervals and clock skew).
- A topic is flagged **fading** when any card is due, its best retrievability $R < 0.6$, or it hasn't been assessed in 14 days with no live cards. Sage opens a review session (`start_review`) when cards are due; you can ask for one any time.

The sidebar mastery panel draws $c$ per topic plus the fading badge.

## Modes

| Mode | Context | Web search |
| --- | --- | --- |
| **Normal** (default) | Your files first, plus general knowledge | On, if `SEARXNG_URL` set |
| **Strict** | Uploaded PDF only: plan mirrors its sections, content and quiz stay in it | Off |

Toggle with the mode button above the reply box (see [[ui|Using the web UI]]).

## Screenshots

A diagnostic probe on gyroscope physics, answers graded live with correct and incorrect coloring:

![A diagnostic probe on gyroscope physics, answers graded live with correct and incorrect coloring](img/probe.gif)

A teaching turn on torque and precession, with formulas and citation chips:

![A teaching turn on torque and precession, with formulas and citation chips](img/teach.gif)

## See also
- [[index|Sage]]
- [[ui|Using the web UI]]
- [[latex-notes|LaTeX notes]]