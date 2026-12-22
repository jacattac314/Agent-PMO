# Agent PMO · Hermes

**An evidence-driven AI delivery control plane for coordinating agents, projects and distributed execution.**
One request goes in. Hermes picks the agent and the device, holds anything consequential for human approval, and returns one result with evidence.

![Python](https://img.shields.io/badge/Python-FastAPI-0b1727?logo=python&logoColor=white)
![SQLite](https://img.shields.io/badge/State-SQLite%20WAL-0b1727?logo=sqlite&logoColor=white)
![Network](https://img.shields.io/badge/Network-Tailscale%20only-0b1727?logo=tailscale&logoColor=white)

![Architecture: an iPhone or desktop operator sends a request to a local-first coordinator. A policy gate routes approved work to a selected project device. A durable record holds approvals, jobs and results for the operator.](docs/architecture.svg)

[Example run](docs/walkthrough.md) · [Architecture](docs/architecture.md) · [Hermes v2 spec](docs/hermes-agent-v2.md) · [Decisions](adrs/README.md) · [Runbooks](runbooks/README.md) · [Roadmap](ROADMAP.md)

---

## Project at a glance

Hermes is designed to turn an objective into delegated work, independently verified results and measurable operational improvements. The public repository is a documentation-first portfolio with selected assurance code; the private application is not distributed here.

| Evidence level | Current scope |
| --- | --- |
| Public implementation | Assurance gate, research intake and CI workflow |
| Owner-reported local implementation | Control plane, mobile PWA, security, agent routing and heartbeat pilot |
| Roadmap | Durable execution history, independent evidence collection, distributed execution and supervisor feedback |

**Start here:** [Workforce and execution roadmap](docs/architecture/WORKFORCE-AND-EXECUTION-ROADMAP.md) · [System architecture](docs/architecture/HERMES-SYSTEM.md) · [Assurance architecture](docs/architecture/EAC-AEIL.md)

## The problem

Once work spans several AI agents and several computers, three questions get hard to answer:

1. **What is running, and where?**
2. **What is waiting on me?**
3. **Did "done" mean anything actually passed?**

Agent PMO answers them by separating *deciding* (routing, policy, approval) from *doing* (the agents). Agents propose and execute. They never authorize themselves.

## How it works

> **ask in chat → plan saved to the project → delegate safely → verify the result → notify once**

| Design decision | Why it matters |
| --- | --- |
| **Route by active project**, not by the last device used | Work follows the checkout that owns the project, and the device stays visible to the operator. |
| **Check policy before dispatch**, outside the model | Sensitive actions wait for the operator. Denied, expired or out-of-scope requests never run. A model reply is never authorization. |
| **Pause when a device is offline** | The job shows as *queued*, not successful, and scope and approval are rechecked before it resumes. |
| **Lead with the result, attach evidence** | Device, outcome and test evidence are reported separately from the agent's own explanation. |
| **Subscription-first routing** | Agents run through the official CLIs on existing plans; API keys are stripped from the environment so nothing bills by accident ([ADR 0002](adrs/0002-subscription-first-agent-routing.md)). |

## What's built

Reported as implemented and locally tested in a private codebase on my own hardware (`overseer/hermes_v2/`). These private test results are historical owner-reported evidence, not independently reproducible from this repository. This public repository holds the design, decisions and operating procedures; it is not a hosted service.

| Capability | Where | How it's verified |
| --- | --- | --- |
| **Control plane and mobile PWA** | `app_main.py`, `static/index.html` | pytest (61/61) and 13 Playwright gates: 390 px phone and 1440 px desktop, light and dark themes, XSS sanitization |
| **Durable state and live sync** | `storage.py`, `events.py` | SQLite in WAL mode with multi-thread isolation, restart recovery and online backups; Server-Sent Events for chat and per-run streams |
| **Security and approval guardrails** | `security.py`, `worktree_sandbox.py` | HttpOnly session, Bearer and Tailscale auth; `Origin` CSRF checks; a sandboxed `/preview/` with its own CSP; each change built in an isolated git worktree, then **Approve & Merge** or **Discard** |
| **Per-project checklists with trusted checks** | `checklist.py`, `project_checks.py` | Steps move to *verified* only on evidence from operator-configured check commands, not on an agent's word |
| **Multi-agent coordination** | `chat_engine.py` | `@mention` and keyword routing across Claude, Codex, Gemini, Grok, Muse and local models; staged hand-off with automatic failover when an agent hits its plan limit |
| **Heartbeat (opt-in pilot)** | `heartbeat.py` | Tested with a fake clock and a fake agent adapter, plus a live single-tick dry run (details below) |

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
| Control plane, PWA, state, security, checklists | **Owner-reported local verification** |
| Hourly heartbeat loop | **Built, off by default** (`HERMES_HEARTBEAT_SCHEDULER_ENABLED=0`) until the pilot is enabled |
| Optional providers (`@grok`, `@muse`) and `ntfy` push | **Optional**, configured through local `.env`, never committed |
| Hub-to-worker turn dispatch (`node_agent.py`) | **Partial**: authenticated health probing works; routing a turn to a chosen worker is next |
| Local voice (`mlx-whisper`, `POST /chat/voice`) | **Designed, not built** ([spec](docs/voice-cli.md)) |

## Tech stack

Python · FastAPI · Uvicorn · SQLite (WAL) · Server-Sent Events · installable PWA · pytest · Playwright · git worktrees · Tailscale Serve · Claude Code, Codex and Gemini CLIs · Ollama and LM Studio for local models · Apple Silicon (Mac Studio hub, MacBook worker, iPhone operator)

## Repository map

| Path | What's there |
| --- | --- |
| [`docs/`](docs/README.md) | Architecture, the Hermes v2 interface spec, an example run, the voice design and the tooling shortlist |
| [`adrs/`](adrs/README.md) | Architecture Decision Records: why the system is shaped this way |
| [`runbooks/`](runbooks/README.md) | How to start, verify and recover the hub |
| [`ROADMAP.md`](ROADMAP.md) | Phases, what's next and what's done |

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
