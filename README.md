# Agent-PMO

Central architecture hub, interface contracts, decision records, and operational runbooks for local-first multi-agent workflows and remote operator control planes.

## System Topology

```mermaid
flowchart LR
    Mobile["iPhone / Mobile PWA"] -->|Tailscale HTTPS :8443| Studio["Mac Studio Primary Hub<br/>Hermes Control Plane :8765"]
    MacBook["MacBook Dev / Operator"] -->|Tailscale HTTPS :8443| Studio
    Studio -->|Bearer Auth HTTP :8766| Worker["MacBook Worker Daemon<br/>node_agent.py"]
    Studio --> Engine["tri-chat / chat_engine.py<br/>Staged Multi-Agent Router"]
    Studio --> Checklists["Per-Project Checklists<br/>ALLOWED_PROJECT_ROOTS"]
    Engine --> CLIs["Subscription CLIs<br/>claude · codex · gemini/agy"]
    Engine -.-> OptionalAPIs["Optional APIs<br/>grok · muse"]
    Voice["Voice CLI / Mobile Mic<br/>(Blueprint — mlx-whisper)"] -.->|POST /chat/voice| Studio
```

## Active Tracks & Verification Status

> **Core Workflow:** ask in chat → save plan in project drawer → delegate safely → verify result → notify once.

### Demonstrated & Verified Locally (`overseer/hermes_v2/`)
| Capability | Implementation Surface | Verification Scope |
| :--- | :--- | :--- |
| **Hermes Agent v2 Control Plane & iMessage-Style PWA** | `overseer/hermes_v2/app_main.py`, `static/index.html` | Verified locally via pytest + 13 Playwright browser gates (390px mobile & 1440px desktop, light/dark, XSS sanitization, inline Emerald V10 typing-to-reply transition) |
| **SQLite WAL Multi-Thread Persistence & Live Sync** | `overseer/hermes_v2/storage.py`, `events.py` | Verified locally (WAL mode, multi-thread isolation, restart recovery, SSE `/chat/events` & `/chat/runs/{id}/stream`) |
| **Security & Approval Guardrails** | `overseer/hermes_v2/security.py`, `worktree_sandbox.py` | Verified locally (sandboxed `/preview/` CSP, `Origin` CSRF checks, HttpOnly session/Bearer/Tailscale auth, isolated git worktrees with `Approve & Merge` / `Discard`) |
| **Per-Project Checklists & Trusted Checks** | `overseer/hermes_v2/checklist.py`, `project_checks.py` | Verified locally (AEIL status progression, evidence-backed verification, operator-configured check commands) |
| **tri-chat Multi-Agent Router** | `overseer/bin/tri-chat`, `overseer/hermes_v2/chat_engine.py` | Verified locally (explicit `@mentions`, automatic routing, quota failover, Debate/Coordinate/Parallel modes) |

### Implemented on Isolated Branch & Verified via Test Adapters (`feat/hermes-heartbeat`)
| Capability | Implementation Surface | What Is Verified vs. Simulated |
| :--- | :--- | :--- |
| **Hermes Agent Heartbeat (Opt-In Pilot)** | `heartbeat.py`, `storage.py`, `app_main.py`, `static/index.html` (`#heartbeatToggle` in `#checklistDrawer`) | **Verified with `FakeClock`, `FakeAgentAdapter`, and in-memory notifier:** off by default per project & scheduler; priority ordering; plan-before-dispatch (no start ping); safe auto-run while risky actions wait for explicit operator approval; pilot limit (1 executing task, up to 2 agents: 1 worker + 1 read-only reviewer; review ≠ approval); healthy long runs surviving hourly ticks via checkpoints; stall recovery without blindly replaying unknown outcomes; 2-fix failure stop without weakening tests; silent idle/unchanged blockers; single notification per verified result or new blocker. **Simulated / not yet run live:** 60-minute wall-clock background loop, live LLM CLI turns during Heartbeat ticks, and live push delivery (scheduler intentionally left OFF until pilot is enabled). |

### Planned / Optional Runtime Features (Not Connected by Default)
| Track / Feature | Status | Local Spec | Source Document |
| :--- | :--- | :--- | :--- |
| **Local-First Voice CLI (`mlx-whisper` + `/chat/voice`)** | Planned (Blueprint) | [docs/voice-cli.md](docs/voice-cli.md) | [Google Doc](https://docs.google.com/document/d/1zbbGP94O5NqeMg-ueoPaybil3z0C7jlZxFfrzZKh7Ak/edit) |
| **Optional Providers (`@grok`, `@muse`) & Live `ntfy` Push** | Optional (Unconfigured until keys/topic set in `.env`) | [docs/hermes-agent-v2.md](docs/hermes-agent-v2.md) | [Google Doc](https://docs.google.com/document/d/19oM-BUUCC0OrXR9YFqdFjjFR1bQDtCJxsnRHas5RCqI/edit) |
| **Remote Worker Dispatch Selector (`node_agent.py`)** | Planned (Health probing implemented; remote turn dispatch pending) | [docs/tri-chat.md](docs/tri-chat.md) | [Google Doc](https://docs.google.com/document/d/13qhYtFUSOvwJcmaOshGiuloeE8KWaTQcpz7McvxMgdo/edit) |

## Repository Layout

- [ROADMAP.md](ROADMAP.md) — Phased milestones across tracks and compute surfaces.
- [TASKS.md](TASKS.md) — Active backlog and cross-track task board.
- [docs/](docs/README.md) — Grounded architecture specs, system topology, and HTTP/state contracts.
- [adrs/](adrs/README.md) — Architecture Decision Records (`NNNN-title.md`).
- [runbooks/](runbooks/README.md) — Operational procedures for startup, health checks, testing, and recovery.

## Compute Surfaces

- **Mac Studio (Primary Hub):** Hosts the Hermes Agent v2 FastAPI control plane (`127.0.0.1:8765`, exposed privately via Tailscale `:8443`), local subscription CLIs, project workspaces, and shared state under `~/.overseer/tri-chat/`.
- **MacBook (Workstation & Worker Node):** Acts as both an operator workstation and a remote worker node (`node_agent.py` on `:8766`, authenticated via `NODE_AUTH_TOKEN`).
- **Mobile (Remote Operator Surface):** Accesses the Hermes iMessage-style PWA over Tailscale for chat, multi-agent coordination, project checklist execution, and notifications.

## Conventions & Public Repo Hygiene

- **Markdown-first truth:** Keep specs, interface contracts, and runbooks version-controlled here; link external Google Docs as collaborative upstream references.
- **Record durable decisions:** Promote settled architectural trade-offs into numbered ADRs in [adrs/](adrs/README.md) using [adrs/0000-template.md](adrs/0000-template.md).
- **Keep PMO synchronized:** Update [TASKS.md](TASKS.md), [ROADMAP.md](ROADMAP.md), and the relevant track doc in [docs/](docs/README.md) whenever capabilities ship or contracts change.
- **Public repo hygiene:** This repository is public. Never commit `.env` files, bearer tokens, API keys, real Tailscale domains/IPs, phone numbers, or raw machine inventories—use placeholders (e.g., `<host>.<tailnet>.ts.net`).
