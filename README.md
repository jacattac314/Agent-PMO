# Agent PMO · Hermes

![Architecture: an iPhone or desktop operator sends a request to a local-first coordinator. Policy gates route approved work to a selected project device. A durable record holds approvals, jobs and results for the operator.](docs/architecture.svg)

**A local-first control plane for supervising AI-assisted development from a phone.** One request goes in. Hermes picks the agent and project device, puts consequential actions in front of the operator, and returns one result with evidence.

**Architecture & PMO hub by Jack McCarthy.** This public repository holds the architecture, interaction design, decision records, and operational runbooks. Live execution runs locally on private developer hardware (`overseer/hermes_v2/`), not as a hosted public service.

[Example run](docs/walkthrough.md) · [Architecture decisions](docs/architecture.md) · [Open-source roadmap](docs/tooling.md) · [Roadmap](ROADMAP.md) · [Tasks](TASKS.md) · [ADRs](adrs/README.md) · [Runbooks](runbooks/README.md)

## The Problem

When work spans several AI tools and computers, it's hard to know what's running, what needs approval, and whether "done" means anything actually passed. Hermes separates those decisions from the agents doing the work.

| Design decision | Why it matters |
| --- | --- |
| Route by active project, not just the last device used | Work follows the checkout that owns the project; device context stays visible. |
| Check policy before dispatch | The operator approves sensitive requests. Denied, expired, or out-of-scope requests do not run. |
| Pause when a node is unavailable | Show the job as queued, not successful. Recheck scope and authorization before resuming. |
| Lead with the result and attach evidence | Report the device, outcome, and test evidence separately from the agent's explanation. |

## Core Workflow & Verification Status

> **ask in chat → save plan in project drawer → delegate safely → verify result → notify once**

### Demonstrated & Verified Locally (`overseer/hermes_v2/`)
| Capability | Implementation Surface | Verification Scope |
| :--- | :--- | :--- |
| **Hermes Agent v2 Control Plane & Mobile PWA** | `app_main.py`, `static/index.html` | Verified locally via pytest (61/61) + 13 Playwright browser gates (390px phone & 1440px desktop, light/dark, XSS sanitization, inline Emerald V10 typing-to-reply transition) |
| **SQLite WAL Multi-Thread Persistence & Live Sync** | `storage.py`, `events.py` | Verified locally (WAL mode, multi-thread isolation, restart recovery, SSE `/chat/events` & `/chat/runs/{id}/stream`, online backups) |
| **Security & Approval Guardrails** | `security.py`, `worktree_sandbox.py` | Verified locally (sandboxed `/preview/` CSP, `Origin` CSRF checks, HttpOnly session/Bearer/Tailscale auth, isolated git worktrees with `Approve & Merge` / `Discard`) |
| **Per-Project Checklists & Trusted Checks** | `checklist.py`, `project_checks.py` | Verified locally (AEIL status progression, evidence-backed verification, operator-configured check commands) |
| **Hermes Agent Heartbeat (Opt-In Pilot)** | `heartbeat.py`, `storage.py`, `static/index.html` | **Verified via `FakeClock` + `FakeAgentAdapter` + live pilot dry-run:** off by default per project & scheduler; priority ordering; plan-before-dispatch (no start ping); safe auto-run while risky actions wait for explicit operator approval; pilot limit (1 executing task, up to 2 agents: 1 worker + 1 read-only reviewer; review ≠ approval); healthy long runs surviving hourly ticks via checkpoints; stall recovery without blindly replaying unknown outcomes; 2-fix failure stop without weakening tests; silent idle/unchanged blockers; single verified/blocker notification; live single-tick pilot dry-run verified on Emerald V10 transition. |

### Simulated, Optional, or Planned Runtime Features
| Feature | Current State | Spec |
| :--- | :--- | :--- |
| **Hourly Background Heartbeat Loop** | Implemented (`HERMES_HEARTBEAT_SCHEDULER_ENABLED=0` by default); 60-minute wall-clock cadence verified via `FakeClock`, left off until pilot enabled | [docs/hermes-agent-v2.md](docs/hermes-agent-v2.md) |
| **Local-First Voice CLI (`mlx-whisper` + `/chat/voice`)** | Planned (Blueprint — not demonstrated by this repo) | [docs/voice-cli.md](docs/voice-cli.md) |
| **Optional Providers (`@grok`, `@muse`) & `ntfy` Push** | Optional (configured via local `.env` keys/topic; never stored in repo) | [docs/hermes-agent-v2.md](docs/hermes-agent-v2.md) |
| **Remote Worker Turn Dispatch (`node_agent.py`)** | Planned (Bearer-auth health probing implemented; remote turn selector pending) | [docs/tri-chat.md](docs/tri-chat.md) |

## Repository Layout

- [docs/](docs/README.md) — Architecture overview, walkthrough, tooling roadmap, and local HTTP/state specs.
- [adrs/](adrs/README.md) — Architecture Decision Records (`NNNN-title.md`).
- [runbooks/](runbooks/README.md) — Startup, verification, and recovery runbooks.
- [ROADMAP.md](ROADMAP.md) & [TASKS.md](TASKS.md) — Phased milestones and cross-track backlog.

## Public Repo Hygiene

This repository is public. Never commit `.env` files, bearer tokens, API keys, real Tailscale domains/IPs, phone numbers, or raw machine inventories—use placeholders (e.g., `<host>.<tailnet>.ts.net`).
