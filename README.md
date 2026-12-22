# Agent PMO · Hermes

**A local-first control plane for supervising AI coding agents across Mac Studio, MacBook, Surface, and iPhone.**
One request goes in. Hermes picks the agent and device, enforces deterministic policy outside the model, runs an independent AEIL quality gate, and returns one result with tamper-evident evidence.

![Python](https://img.shields.io/badge/Python-3.12%20%7C%20FastAPI-0b1727?logo=python&logoColor=white)
![SQLite](https://img.shields.io/badge/State-SQLite%20WAL%20%2B%20FTS5-0b1727?logo=sqlite&logoColor=white)
![CI Tests](https://img.shields.io/badge/CI%20unittest-31%2F31%20passing-65e5bd)
![Drills](https://img.shields.io/badge/Failure%20Drills-6%2F6%20gates-65e5bd)
![Network](https://img.shields.io/badge/Network-Tailscale%20only-0b1727?logo=tailscale&logoColor=white)

![7-Layer Hermes System Architecture](docs/architecture-7-layer.svg)

[Architecture](docs/architecture.md) · [v1.2 System Plan](docs/architecture/HERMES-SYSTEM.md) · [Hermes v2.1 Spec](docs/hermes-agent-v2.md) · [Example run](docs/walkthrough.md) · [Decisions (ADRs)](adrs/README.md) · [Runbooks](runbooks/README.md) · [Roadmap](ROADMAP.md)

---

## The problem

Once work spans several AI agents and several computers, three questions get hard to answer:

1. **What is running, and where?**
2. **What is waiting on me?**
3. **Did "done" mean anything actually passed?**

Agent PMO answers them by separating *deciding* (routing, policy, EAC governance, human approval) from *doing* (the agents). Agents propose and execute inside isolated worktrees. They never authorize themselves.

## How it works

> **ask in chat or local voice → plan & policy gate → dispatch to authorized device → AEIL independent audit & checks → verify & notify once**

| Design decision | Why it matters |
| --- | --- |
| **Route by active project & `node_id`** | Work targets the authorized checkout on Mac Studio, MacBook, or Surface without silently switching devices ([ADR 0005](adrs/0005-cross-platform-worker-and-surface-node.md)). |
| **Shared policy gate outside the model** | Hub and workers evaluate the same deterministic rules. Sensitive actions require bound, expiring human approval; agent actors are blocked ([ADR 0004](adrs/0004-policy-gate-outside-the-model.md)). |
| **Offline queue & idempotent delivery** | Offline workers queue jobs cleanly and revalidate scope and approval expiry before resuming; duplicate `job_id` dispatches never replay side effects. |
| **AEIL quality gate & EAC governance** | `Implement -> Test -> Independent Audit -> Correct -> Retest -> Verify -> Checkpoint` with distinct auditors, SHA-256 manifests, and hash-chained audit logs ([ADR 0006](adrs/0006-unified-aeil-and-eac-quality-gate.md)). |
| **Subscription-first & vendor-neutral** | `clean_env()` strips metered API keys before launching official CLIs; persistent quota exhaustion fails over automatically; optional Antigravity adapter stays fail-closed ([ADR 0002](adrs/0002-subscription-first-agent-routing.md), [ADR 0007](adrs/0007-vendor-neutral-provider-and-antigravity-adapter.md)). |

## What’s implemented & verified in this repository

The full reference control plane, cross-platform worker daemon, AEIL quality gate, and GitHub development assurance package live in `hermes/` and `assurance/`, verified by **31 automated tests** (including live Hub↔Worker HTTP, real `git worktree` merges/discards, local `ntfy` HTTP delivery, 8 mocked Antigravity P0 contract tests, and 6 failure-recovery drills) via GitHub Actions CI.

| Capability | Where | Verification |
| --- | --- | --- |
| **Control plane hub & XSS-safe PWA** | `hermes/hub.py`, `hermes/static/index.html`, `hermes/events.py`, `hermes/readiness.py` | Live ASGI HTTP tests, SSE streaming, 12-point readiness audit, CSRF `Origin`, HttpOnly cookie unlock, sandboxed `/preview/` CSP |
| **Cross-platform worker & `node_id` routing** | `hermes/worker.py`, `hermes/dispatcher.py` | Live Hub↔Surface/MacBook HTTP forwarding, constant-time Bearer auth, offline queueing, reconnect approval revalidation, duplicate `job_id` idempotency |
| **Shared policy gate & EAC governance** | `hermes/policy.py`, `hermes/eac.py`, `hermes/security.py` | Fail-closed policy, path-traversal guards, bound expiring human approvals, blind proposals, independent challenge |
| **Multi-agent router & Antigravity adapter** | `hermes/providers.py`, `hermes/antigravity_adapter.py`, `hermes/router.py` | `clean_env()` key stripping, 3-stage `coordinate` / `parallel`, persistent SQLite quota failover, 8/8 mocked Antigravity P0 gates (`live_verified=False`) |
| **Worktrees, parallel checklists & Heartbeat** | `hermes/worktree.py`, `hermes/checklist.py`, `hermes/heartbeat.py` | Real `git worktree` Approve & Merge / Discard, concurrent isolated checklist runs, trusted check commands, fake-clock Heartbeat pilot |
| **Unified AEIL & GitHub assurance** | `hermes/aeil.py`, `assurance/` | Bounded retry loop, distinct auditor enforcement, SHA-256 manifest tamper detection, hourly GitHub PR/CI/review gate |
| **Durable memory, FTS5, audit, traces, voice, `ntfy`, GitHub reader** | `hermes/storage.py`, `hermes/telemetry.py`, `hermes/notifications.py`, `hermes/voice.py`, `hermes/github_readonly.py` | SQLite WAL crash recovery, online backup, FTS5 search, SHA-256 audit chain tamper check, OTel bridge, local `ntfy` HTTP, audio-disposing voice STT + WER benchmark, read-only PR check summary |

## Status: CI-Verified vs. Hardware Rollout

| Area | State |
| --- | --- |
| Control plane, cross-platform worker, `node_id` dispatch, parallel worktrees, FTS5, AEIL, EAC, Heartbeat, `ntfy`, local voice pipeline, read-only GitHub PR checks, tracing, 6 failure drills | **Implemented & verified in CI (`31/31` tests)** |
| Mac Studio live hub + 1-week Heartbeat pilot + iPhone `ntfy` push | **Ready for hardware rollout** ([Runbook 0001](runbooks/0001-hub-operations.md), [Runbook 0004](runbooks/0004-heartbeat-pilot-and-ntfy-rollout.md)) |
| Physical MacBook & Surface Tailscale worker activation | **Ready for hardware rollout** ([Runbook 0002](runbooks/0002-worker-bootstrap-and-token-rotation.md)) |
| Apple Silicon `mlx-whisper` vs. `whisper.cpp` hardware benchmark | **Harness built; pending physical audio run** ([docs/voice-cli.md](docs/voice-cli.md)) |
| Live Antigravity CLI execution (`live_enabled=True`) | **Gated off (`live_verified=False`)** until live CLI/auth/sandbox checks pass on approved worker |

## Quickstart (Local Verification)

```bash
python3 -m pip install -e ".[dev]"
python3 -m unittest discover -s tests -p "test_*.py" -v
```

Run a local demo hub with zero-cost fake providers:

```bash
hermes-hub --demo-fake --root .
```

## Repository map

| Path | What's there |
| --- | --- |
| [`hermes/`](hermes/) | Control plane hub, cross-platform worker, policy gate, EAC, AEIL, providers, Antigravity adapter, storage/FTS5/audit, voice, `ntfy`, read-only GitHub client, PWA |
| [`assurance/`](assurance/) | Fail-closed hourly GitHub PR/CI/independent-review evidence gate and escalation history |
| [`tests/`](tests/) | 31 automated unit, contract, live Hub↔Worker HTTP, PWA hygiene, and 6 failure-recovery drill tests |
| [`docs/`](docs/README.md) | 7-layer diagram, architecture, v1.2 system plan, Hermes v2.1 HTTP spec, walkthrough, voice spec, tooling shortlist |
| [`adrs/`](adrs/README.md) | ADRs 0001–0007 capturing durable architectural trade-offs |
| [`runbooks/`](runbooks/README.md) | Runbooks 0001–0004 for hub ops, MacBook/Surface worker bootstrap, failure drills, and Heartbeat/`ntfy` rollout |
| [`ROADMAP.md`](ROADMAP.md) | Hardware rollout checklist and completed milestones |

## Public-repo hygiene

No `.env` files, tokens, API keys, real Tailscale hostnames or IPs, phone numbers, or machine inventories are committed. Examples use placeholders such as `<hub-host>.<tailnet>.ts.net`.

## About

Designed and built by **Jack McCarthy**, a Technical Program Manager (PMP, SSM) working on AI/ML delivery and forward-deployed engineering. I build legible control planes: the orchestration layer that makes scattered intelligence operate as one system you can see into and steer.

[Portfolio](https://jack-mccarthy-portfolio.vercel.app/) · [LinkedIn](https://www.linkedin.com/in/thomas-mccarthy-pmp-ssm-23829b151)
