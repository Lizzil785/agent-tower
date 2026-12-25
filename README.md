# Agent Tower

A lightweight coordination layer for running multiple AI coding agents together.

Instead of each agent working in isolation, Agent Tower gives them a shared meeting room (message queue), a task board with a five-state lifecycle, and decision gates where a human approves before work proceeds. A patrol brief summarizes what happened while you were away, and a static HTML board shows the current state at a glance.

## Why

I run several AI agents side by side (Codex, OpenCode, and others) for coursework, competitions, and side projects. They are great individually, but they don't naturally coordinate. Agent Tower is my experiment in giving them shared state and a human-in-the-loop checkpoint, without locking into any single vendor's orchestrator.

## What's inside

- `tower.py` — pure Python standard library, no dependencies, no API keys stored
- `board.html` — static dashboard for tasks and messages

## Status

MVP v0.2. Next step: adapters that dispatch tasks to agent CLIs non-interactively and collect results back onto the board.
