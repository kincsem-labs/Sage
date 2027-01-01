---
title: Sage
description: "Sage, an adaptive AI tutoring assistant"
---
# Sage

Sage is an adaptive AI tutor. It ingests your study files, probes what you already know, builds a plan, teaches each topic through a grounded streaming chat, then runs a final quiz and re-teaches whatever didn't stick. Run it yourself and use it for whatever you're studying. The project is under active development, so expect rough edges and the occasional breaking change.

## Start with these

- [[learning-loop|How Sage teaches]]: the tutoring arc of probe, planning, dense teaching, a full final quiz, and re-teaching what didn't stick.
- [[latex-notes|LaTeX notes]]: point Sage at a LaTeX notes folder and it ingests, pairs, and quizzes over your notes.
- [[setup|Setup & deployment]]: requirements, the .env file, one-command start, and LAN & Tailscale access.
- [[environment|Environment variables]]: API_URL / API_KEY / MODEL, SEARXNG_URL, HOST, PORT, and the limits.
- [[ui|Using the web UI]]: streaming chat, answer cards, and the file source viewer.
- [[architecture|Architecture]]: the SSE chat stream, structured outputs, and the SQLite data model, in detail.
- [[security|Security]]: trusted-network-only deployment and the password gate.