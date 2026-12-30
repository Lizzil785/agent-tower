# Agent Tower

A lightweight coordination layer for running multiple AI coding agents together.

Instead of each agent working in isolation, Agent Tower gives them a shared meeting room (message queue), a task board with a five-state lifecycle, decision gates where a human approves before work proceeds, lease-based claim recovery, and adapters that dispatch tasks to agent CLIs non-interactively and collect results back onto the board. A patrol brief summarizes what happened while you were away, and a static HTML board shows the current state at a glance.

## Why

I run several AI agents side by side (Codex, OpenCode, Mistral Vibe, and others) for coursework, competitions, and side projects. They are great individually, but they don't naturally coordinate. Agent Tower is my experiment in giving them shared state and a human-in-the-loop checkpoint, without locking into any single vendor's orchestrator.

## What's inside

- `tower.py` — pure Python standard library, no dependencies, no API keys stored
- `adapters.py` — dispatch adapters for OpenCode, Mistral Vibe, and Codex CLIs
- `diffbot_extract.py` — optional Diffbot article extraction into a news pool
- `test_tower.py` / `test_dispatch.py` — 35 tests, all offline (mocked subprocess)
- `board.html` — static dashboard for tasks and messages

## Key mechanisms

**Lease-based claim recovery.** When an agent claims a task it gets a lease (default 30 minutes) and must heartbeat to extend it. If the agent dies mid-task, the next patrol/board sweep returns the task to the todo pool automatically. After three reclaims the task is marked blocked for human attention instead of looping forever.

**Dispatch with an acceptance gate.** `dispatch` claims a task, runs the assigned agent CLI non-interactively, and on success moves the task to `awaiting_decision` — never straight to done. A human (or the coordinating agent) reviews the result before it counts. `run-queue` dispatches todo tasks in order, skipping any task that has a decision gate.

**No keys in the tower.** Each agent keeps its own login/key in its own tool. The tower only passes briefs and collects results. The optional Diffbot module reads its token from the `DIFFBOT_TOKEN` environment variable only.

## Quick start

```bash
python tower.py init
python tower.py task-add "Review slide 2" --owner codex --brief "Check for text overlap, report with page numbers"
python tower.py patrol
python tower.py board        # generates board.html
python tower.py dispatch Txxxxxx --timeout 600
python tower.py run-queue --max 3
python test_tower.py && python test_dispatch.py
```

## Status

v0.4 (2026-12-30): meeting room, five-state task board, decision gates, lease recovery, Diffbot news pool, and CLI dispatch adapters for OpenCode / Vibe / Codex, verified against the installed CLI versions. Next: a real end-to-end trial task and a cloud seat (Devin) that returns work as pull requests.
