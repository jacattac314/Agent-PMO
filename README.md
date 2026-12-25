# Agent PMO · Hermes

**A personal, local-first AI Delivery Manager — an engineering team in your pocket.**
Type a goal, answer 1–2 quick multiple-choice clarifications (or press Enter), and Hermes plans the work, runs it locally on `qwen3:30b` with subscription escalation when needed, holds consequential actions for approval, and surfaces one Apple-meets-Linear Mission Control screen (`/home`) with test evidence.

![CI](https://github.com/jacattac314/Agent-PMO/actions/workflows/ci.yml/badge.svg)
![License: MIT](https://img.shields.io/badge/License-MIT-0b1727)
![Python](https://img.shields.io/badge/Python-FastAPI-0b1727?logo=python&logoColor=white)
![SQLite](https://img.shields.io/badge/State-SQLite%20WAL%20%2B%20FTS5-0b1727?logo=sqlite&logoColor=white)
![Tests](https://img.shields.io/badge/pytest-91%2F91%20(local)-65e5bd)
![Playwright](https://img.shields.io/badge/Playwright-browser%20gates-65e5bd)
![Network](https://img.shields.io/badge/Network-Tailscale%20only-0b1727?logo=tailscale&logoColor=white)

![Architecture: an iPhone or desktop operator sends a request to a local-first coordinator. A policy gate routes approved work to a selected project device. A durable record holds approvals, jobs and results for the operator.](docs/architecture.svg)

[Example run](docs/walkthrough.md) · [Architecture](docs/architecture.md) · [Hermes v2 spec](docs/hermes-agent-v2.md) · [Decisions](adrs/README.md) · [Runbooks](runbooks/README.md) · [Roadmap](ROADMAP.md)

---

## The problem

Once work spans several AI agents and several computers, three questions get hard to answer:

1. **What is running, and where?**
2. **What is waiting on me?**
3. **Did "done" mean anything actually passed?**

Agent PMO answers them by separating *deciding* (routing, policy, approval) from *doing* (the agents). Agents propose and execute. They never authorize themselves.

## Vision

1. **Intent-in, verified-work-out:** Drop a rough idea into `/home`, pick from recommended choices (or hit Enter), and walk away while Hermes decomposes, executes, and verifies.
2. **Local-first economics & privacy:** `qwen3:30b` on Apple Silicon (`127.0.0.1:11434`) handles Attempt 1 and routine builds at `$0` marginal cost; hosted subscriptions (`claude`, `codex`, `gemini`) are reserved for Debates and failed-check escalations, with local-only context filtered out.
3. **Calm Mission Control:** One screen (`/home`) tells you in two seconds what Hermes is working on now, what's up next across all projects, and whether anything needs your approval.

## How it works

> **goal → clarify (or Enter) → local-first build + checks → 1-tap Approve & Merge → notify once**

| Design decision | Why it matters |
| --- | --- |
| **Route by active project**, not by the last device used | Work follows the checkout that owns the project, and the device stays visible to the operator. |
| **Check policy before dispatch**, outside the model | Sensitive actions wait for the operator. Denied, expired or out-of-scope requests never run. A model reply is never authorization. |
| **Pause when a device is offline** | The job shows as *queued*, not successful, and scope and approval are rechecked before it resumes. |
| **Lead with the result, attach evidence** | Device, outcome and test evidence are reported separately from the agent's own explanation. |
| **Subscription-first routing** | Agents run through the official CLIs on existing plans; API keys are stripped from the environment so nothing bills by accident ([ADR 0002](adrs/0002-subscription-first-agent-routing.md)). |

## What's built

Implemented in a private codebase on my own hardware (`overseer/hermes_v2/`) and verified locally. This public repository holds the design, decisions and operating procedures; it is not a hosted service.

| Capability | Where | How it's verified |
| --- | --- | --- |
| **Mission Control (`/home`) & Chat PWA** | `app_main.py`, `static/home.html`, `static/index.html` | `pytest` (91/91) + Playwright gates (390 px phone & 1440 px desktop, light/dark, XSS sanitization); Apple-meets-Linear `/home` with Emerald Heartbeat hero, cross-project drag-and-drop, and 1-tap worktree approvals |
| **Goal Clarify & Local-First Build** | `heartbeat.py`, `checklist.py` | `POST /goals/clarify` + `POST /goals/launch` (Enter-to-launch); Attempt 1 on `qwen3:30b` (`127.0.0.1:11434`) with hosted escalation on Attempt 2+, parallel worktrees, and `@local` auto-seeding |
| **5-Stage Debate Decision Engine** | `chat_engine.py` | Blind independent proposals → cross-exam → 5-criteria ranking (Impact, Feasibility, Effort, Risk, Evidence) → max 2 rounds with early convergence stop → single expandable verdict |
| **Durable State, FTS5 Search & Live Sync** | `storage.py`, `events.py` | SQLite WAL + FTS5 (`GET /search`) across transcripts and checklists, restart recovery, online backups, and Server-Sent Events (`/chat/events`) |
| **Security & Approval Guardrails** | `security.py`, `worktree_sandbox.py` | HttpOnly session, Bearer and Tailscale auth; `Origin` CSRF checks; sandboxed `/preview/` CSP; isolated git worktrees with **Approve & Merge** / **Discard**; local-only history filter |
| **Heartbeat Pilot & Voice** | `heartbeat.py`, `voice.py` | Heartbeat pilot enabled (`hermes-digest`); `POST /chat/voice` local `mlx-whisper` adapter (temp-file cleanup); `ntfy` mobile push & `node_id` worker forwarding |

<details>
<summary><b>Heartbeat: what the pilot guarantees</b></summary>

- Off by default, per project and for the scheduler.
- Plans before dispatching; low-risk steps auto-run, risky ones wait for explicit approval.
- Pilot limit: one executing task, at most two agents (one worker and one read-only reviewer). Review is not approval.
- Long runs survive hourly ticks through checkpoints.
- Stalls recover without blindly replaying an action whose outcome is unknown.
- Stops after two failed fixes, without weakening tests.
- Silent when idle or when a blocker hasn't changed; one notification when work is verified or blocked.

</details>

## Status

| Area | State |
| --- | --- |
| Mission Control (`/home`), Goal Clarify, Local-First Build, 5-Stage Debate | **Built and verified locally** (91/91 tests) |
| Heartbeat pilot (`hermes-digest`) + `ntfy` push | **Enabled** (`HERMES_HEARTBEAT_SCHEDULER_ENABLED=1`, `HERMES_LOCAL_FIRST_BUILD=1`) |
| Hub-to-worker turn dispatch (`node_id` on `/chat/send` → `node_agent.py`) | **Built and verified locally** |
| SQLite FTS5 search (`GET /search`) & parallel checklists (`run-parallel`) | **Built and verified locally** |
| Local voice (`POST /chat/voice` via `mlx-whisper`) | **Adapter built & tested (mocked)**; awaiting `mlx-whisper` install & benchmark ([spec](docs/voice-cli.md)) |

## Tech stack

Python · FastAPI · Uvicorn · SQLite (WAL) · Server-Sent Events · installable PWA · pytest · Playwright · git worktrees · Tailscale Serve · Claude Code, Codex and Gemini CLIs · Ollama and LM Studio for local models · Apple Silicon (Mac Studio hub, MacBook worker, iPhone operator)

## Repository map

| Path | What's there |
| --- | --- |
| [`AGENTS.md`](AGENTS.md), [`MEMORY.md`](MEMORY.md) | Shared instructions and project memory for Claude, Gemini and ChatGPT; records are in `knowledge/` |
| [`hermes_exec/`](hermes_exec/README.md) | Runnable: dictate a command, approve it with Face ID, hear the result |
| [`docs/`](docs/README.md) | Architecture, the Hermes v2 interface spec, an example run, the voice design and the tooling shortlist |
| [`schemas/`](schemas/openapi.yaml) | Machine-readable OpenAPI 3.1 contract and JSON Schemas for checklists and nodes |
| [`adrs/`](adrs/README.md) | Architecture Decision Records: why the system is shaped this way |
| [`runbooks/`](runbooks/README.md) | How to start, bootstrap workers, drill recovery, and operate the Heartbeat pilot |
| [`ROADMAP.md`](ROADMAP.md) | Phases, what's next and what's done |
| [`SECURITY.md`](SECURITY.md) | Vulnerability reporting and public-repo hygiene rules |
| [`CONTRIBUTING.md`](CONTRIBUTING.md) | How to propose ADRs, update runbooks, and run local hygiene checks |

## Public-repo hygiene

No `.env` files, tokens, API keys, real Tailscale host names or IPs, phone numbers or machine inventories are committed. Examples use placeholders such as `<hub-host>.<tailnet>.ts.net`.

## About

Designed and built by **Jack McCarthy**, a Technical Program Manager (PMP, SSM) working on AI/ML delivery and forward-deployed engineering. I build legible control planes: the orchestration layer that makes scattered intelligence operate as one system you can see into and steer.

[Portfolio](https://jack-mccarthy-portfolio.vercel.app/) · [LinkedIn](https://www.linkedin.com/in/thomas-mccarthy-pmp-ssm-23829b151)
