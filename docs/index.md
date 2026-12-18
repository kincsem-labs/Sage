---
title: Sage
description: "Sage, an adaptive AI tutoring assistant"
---
# Sage

> **This project is not complete.** Under active development: PDF viewer, citations,
> probe, plan/re-teach, per-card LaTeX, final-quiz loop are rough. Breaking changes likely.

Sage is an adaptive AI tutor. It ingests your study files, teaches you clearly, checks what stuck with a final quiz, and re-teaches the gaps. Run it yourself and use it for whatever you're studying.

## Learning

- [[02-learning-loop|How Sage teaches]]: the tutoring arc of probe, planning, dense teaching, a full final quiz, and re-teaching what didn't stick.
- [[08-latex-notes|LaTeX notes]]: point Sage at a LaTeX notes folder and it ingests, pairs, and quizzes over your notes.

## Run & operate

- [[setup|Setup & deployment]]: requirements, the .env file, one-command start, and LAN & Tailscale access.
- [[environment|Environment variables]]: API_URL / API_KEY / MODEL, SEARXNG_URL, HOST, PORT, and the limits.
- [[ui|Using the web UI]]: streaming chat, answer cards, and the file source viewer.
- [[security|Security]]: trusted-network-only deployment and the password gate.
