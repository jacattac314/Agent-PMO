# Agent PMO · Hermes

**An evidence-driven AI delivery control plane for coordinating agents, projects and distributed execution.**
One request goes in. Hermes picks the agent and the device, holds anything consequential for human approval, and returns one result with evidence.

![CI](https://github.com/jacattac314/Agent-PMO/actions/workflows/ci.yml/badge.svg)
![License: MIT](https://img.shields.io/badge/License-MIT-0b1727)
![Python](https://img.shields.io/badge/Python-FastAPI-0b1727?logo=python&logoColor=white)
![SQLite](https://img.shields.io/badge/State-SQLite%20WAL%20%2B%20FTS5-0b1727?logo=sqlite&logoColor=white)
![Network](https://img.shields.io/badge/Network-Tailscale%20only-0b1727?logo=tailscale&logoColor=white)

![Architecture: an iPhone or desktop operator sends a request to a local-first coordinator. A policy gate routes approved work to a selected project device. A durable record holds approvals, jobs and results for the operator.](docs/architecture.svg)

[Example run](docs/walkthrough.md) · [Architecture](docs/architecture.md) · [Hermes v2 spec](docs/hermes-agent-v2.md) · [Decisions](adrs/README.md) · [Runbooks](runbooks/README.md) · [Roadmap](ROADMAP.md)

---

## Quickstart (60 seconds)

Install the zero-dependency CLI (add `[server]` for the live Foundry Operations Console):

```sh
pip install "git+https://github.com/jacattac314/Agent-PMO.git"
# Optional: include FastAPI/Uvicorn for `hermes console`
pip install "hermes-pmo[server] @ git+https://github.com/jacattac314/Agent-PMO.git"
```

Initialize any git repository and run your first verified agent task:

```sh
hermes init                                         # writes .hermes.toml and gitignores .hermes/
hermes run "Fix failing test in calc.py"            # runs confined agent -> verifies against original tests -> asks approval
hermes verify --base origin/main                    # standalone anti-test-weakening + diff secret scan gate
hermes lineage                                      # inspect Task -> Worktree -> Verdict -> Commit ontology
HERMES_ACCESS_TOKEN=dev-secret hermes console       # launch live Foundry Operations Console at http://127.0.0.1:8765/ops
```

Drop-in GitHub Actions PR gate (`.github/workflows/hermes-verify.yml`):

```yaml
- uses: jacattac314/Agent-PMO/.github/actions/hermes-verify@main
  with:
    base: origin/${{ github.base_ref }}
    checks: python3 -m unittest discover -s tests
```

## Project at a glance

Hermes turns an objective into confined agent work, independently verified evidence, and human-gated merges. The public repository includes the runnable zero-dependency `hermes` CLI, Palantir-style operational ontology, live Foundry Operations Console (`/ops`), and reusable `hermes-verify` GitHub Action.

| Evidence level | Current scope |
| --- | --- |
| Public implementation (CI-verified) | `hermes` CLI (`init`, `run`, `verify`, `lineage`, `console`, `packet`, `status`), Palantir Operational Ontology & Governed Actions, Live `/ops` Console (`Approve & Merge` / `Discard`), `hermes-verify` GitHub Action, and assurance gate |
| Owner-reported local implementation | Mobile PWA (`/chat`), Tailscale multi-node dispatch, local voice (`mlx-whisper`), and heartbeat pilot |
| Roadmap | Distributed multi-node scheduling, richer supervisor feedback, and hosted package registry publishing |

**Benchmark tracking:** [Current metrics, independent certification and comparison protocol](docs/benchmarks.md). Live comparative performance is not yet measured.

**Start here:** [Workforce and execution roadmap](docs/architecture/WORKFORCE-AND-EXECUTION-ROADMAP.md) · [System architecture](docs/architecture/HERMES-SYSTEM.md) · [Assurance architecture](docs/architecture/EAC-AEIL.md)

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

All Hermes code in this repository now lives in one package, `hermes/`. [One Hermes](docs/one-hermes.md) lists where each earlier copy went and what is left to port.

Reported as implemented and locally tested in a private codebase on my own hardware (`overseer/hermes_v2/`). These private test results are historical owner-reported evidence, not independently reproducible from this repository. This public repository holds the design, decisions and operating procedures; it is not a hosted service.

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
| Mission Control (`/home`), Goal Clarify, Local-First Build, 5-Stage Debate | **Owner-reported local verification** (91/91 tests) |
| Heartbeat pilot (`hermes-digest`) + `ntfy` push | **Owner-reported as enabled** (`HERMES_HEARTBEAT_SCHEDULER_ENABLED=1`, `HERMES_LOCAL_FIRST_BUILD=1`) |
| Hub-to-worker turn dispatch (`node_id` on `/chat/send` → `node_agent.py`) | **Owner-reported local verification** |
| SQLite FTS5 search (`GET /search`) & parallel checklists (`run-parallel`) | **Owner-reported local verification** |
| Local voice (`POST /chat/voice` via `mlx-whisper`) | **Owner-reported: adapter built and tested with mocks**; awaiting `mlx-whisper` install & benchmark ([spec](docs/voice-cli.md)) |

## Tech stack

Python · FastAPI · Uvicorn · SQLite (WAL) · Server-Sent Events · installable PWA · pytest · Playwright · git worktrees · Tailscale Serve · Claude Code, Codex and Gemini CLIs · Ollama and LM Studio for local models · Apple Silicon (Mac Studio hub, MacBook worker, iPhone operator)

## Repository map

| Path | What's there |
| --- | --- |
| [`AGENTS.md`](AGENTS.md), [`MEMORY.md`](MEMORY.md) | Shared instructions and project memory for Claude, Gemini and ChatGPT; records are in `knowledge/` |
| [`hermes_exec/`](hermes_exec/README.md) | Runnable: dictate a command, approve it with Face ID, hear the result |
| [`hermes/`](docs/one-hermes.md) | The one Hermes package: control plane, delivery controller, execution controller (`hermes/execution/`) and the Mission Control UI waiting to be ported |
| [`apps/ios/`](apps/ios/HermesApp/README.md) | SwiftUI shell for the iPhone |
| [`archive/`](archive/hermes_v2_snapshot/README.md) | Reference copy of the private `hermes_v2` app, kept only for porting |
| [`docs/`](docs/README.md) | Architecture, the Hermes v2 interface spec, an example run, the voice design and the tooling shortlist |
| [`schemas/`](schemas/openapi.yaml) | Machine-readable OpenAPI 3.1 contract and JSON Schemas for checklists and nodes |
| [`adrs/`](adrs/README.md) | Architecture Decision Records: why the system is shaped this way |
| [`runbooks/`](runbooks/README.md) | How to start, bootstrap workers, drill recovery, and operate the Heartbeat pilot |
| [`ROADMAP.md`](ROADMAP.md) | Phases, what's next and what's done |
| [`SECURITY.md`](SECURITY.md) | Vulnerability reporting and public-repo hygiene rules |
| [`CONTRIBUTING.md`](CONTRIBUTING.md) | How to propose ADRs, update runbooks, and run local hygiene checks |

## Reproduce public assurance tests

From the repository root on the development branch, using Python 3.12:

```sh
python -m unittest discover -s tests -p 'test_assurance_*.py' -v
```

See the [CI workflow](.github/workflows/development-assurance.yml). Passing local tests alone do not establish live agent reliability or independent approval.

## Public-repo hygiene

No `.env` files, tokens, API keys, real Tailscale host names or IPs, phone numbers or machine inventories are committed. Examples use placeholders such as `<hub-host>.<tailnet>.ts.net`.

## About

Designed and built by **Jack McCarthy**, a Technical Program Manager (PMP, SSM) working on AI/ML delivery and forward-deployed engineering. I build legible control planes: the orchestration layer that makes scattered intelligence operate as one system you can see into and steer.

[Portfolio](https://jack-mccarthy-portfolio.vercel.app/) · [LinkedIn](https://www.linkedin.com/in/thomas-mccarthy-pmp-ssm-23829b151)
