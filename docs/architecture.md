# Architecture

[Back to the overview](../README.md)

Agent PMO is the project. **Hermes** is its coordinator. This page explains the seven-layer target architecture, the boundaries and trade-offs behind them, and the verification gates that prove them. Interface-level detail is in the [Hermes v2 spec](hermes-agent-v2.md) and the living [v1.2 system architecture](architecture/HERMES-SYSTEM.md).

![7-Layer Hermes System Architecture](architecture-7-layer.svg)

## Seven Layers and Responsibilities

| Layer | Responsibility | Implementation |
| --- | --- | --- |
| **1. User Experience** | iPhone, Mac, and Surface operator surfaces: group chat, push-to-talk local voice, explicit approval cards, and redacted mobile/desktop alerts. | `hermes/static/index.html`, `hermes/voice.py`, `hermes/notifications.py` |
| **2. Secure Comm Gateway** | HttpOnly session & constant-time Bearer auth, Tailscale HTTPS (`:8443`), CSRF `Origin` checks, CSP sandboxing, and `node_id` device routing. | `hermes/security.py`, `hermes/dispatcher.py` |
| **3. Hermes Control Plane & EAC** | Active-project routing, portfolio checklists, shared deterministic policy gate outside the model ([ADR 0004](../adrs/0004-policy-gate-outside-the-model.md)), Evidence-Anchored Consensus (`EAC`), opt-in Heartbeat scheduler, and SQLite WAL + FTS5 memory. | `hermes/hub.py`, `hermes/policy.py`, `hermes/eac.py`, `hermes/heartbeat.py`, `hermes/storage.py` |
| **4. Multi-Agent Workforce** | Vendor-neutral `AgentProvider` interface across subscription-first CLIs (`claude`, `codex`, `gemini`), optional providers (`grok`, `muse`, `antigravity`, `openhands`), and zero-cost local models (`local`) with persistent quota failover ([ADR 0002](../adrs/0002-subscription-first-agent-routing.md), [ADR 0007](../adrs/0007-vendor-neutral-provider-and-antigravity-adapter.md), [ADR 0010](../adrs/0010-reuse-before-build-and-corrective-aeil.md)). | `hermes/providers.py`, `hermes/antigravity_adapter.py`, `hermes/openhands_adapter.py`, `hermes/router.py` |
| **5. Distributed Execution Plane** | Cross-platform execution across **Mac Studio** (hub/primary), **MacBook** (mobile macOS worker), and **Surface** (Windows worker) with isolated git worktrees, local policy re-checks, and idempotent job dispatch ([ADR 0005](../adrs/0005-cross-platform-worker-and-surface-node.md)). | `hermes/worker.py`, `hermes/worktree.py`, `hermes/checklist.py` |
| **6. AEIL Quality Gate** | Bounded autonomous feedback loop with programmatic corrective state machine (`DETECTED -> PROPOSED -> RANKED -> SELECTED -> EXECUTING -> TESTING -> REVIEWING -> VERIFIED -> CHECKPOINTED`), distinct-family auditor enforcement, Co-Scientist ranking, SHA-256 manifests, and fail-closed GitHub PR assurance ([ADR 0006](../adrs/0006-unified-aeil-and-eac-quality-gate.md), [Migration Register](architecture/CONSOLIDATION-AND-MIGRATION-REGISTER.md)). | `hermes/aeil.py`, `hermes/corrective.py`, `hermes/experiment_harness.py`, `assurance/` |
| **7. Persistent System of Record** | Durable SQLite WAL state + FTS5 search, read-only GitHub PR/CI checks, immutable evidence manifests, hash-chained audit logs (`verify_audit_chain()`), and redacted local/OpenTelemetry traces. | `hermes/storage.py`, `hermes/github_readonly.py`, `hermes/telemetry.py`, `hermes/redaction.py` |

## Trade-offs

- **Single hub vs. distributed control.** One hub makes state and coordination easy to reason about, but it is a single point of failure. The answer is explicit restart recovery (`recover_on_startup()` marking in-flight work `interrupted` instead of blindly replaying) and online SQLite backups, not a consensus cluster ([ADR 0003](../adrs/0003-hub-and-spoke-tailnet-topology.md)).
- **Human approval vs. speed.** Only defined low-risk actions auto-run. Every approval is bound to an exact `job_id`, `action`, `project`, `device`, `payload_hash`, and `expires_at`, and is revalidated at dispatch on both hub and worker. Agent actors cannot approve; unsupported operations and policy errors fail closed.
- **Offline queue vs. duplicate execution.** Every job has an ID and dispatch is idempotent at both hub and worker. Offline devices stay `queued` without silently switching checkouts, and scope/expiry are revalidated before resume.
- **Local-first vs. fully offline.** Coordination state, FTS5 search, audit logs, and voice transcription stay local. Provider-backed agents still need connectivity; local inference is an optional zero-cost route.
- **Evidence vs. privacy.** Record the outcome, timing, SHA-256 manifest, and redacted references. Secrets, bearer tokens, raw prompts, and private home directories are scrubbed by `hermes/redaction.py` before persistence, tracing, or notification.

## Verification Gates

All five core gates (plus quota failover and mid-run restart drills) are continuously exercised in `tests/test_failure_drills.py` ([Runbook 0003](../runbooks/0003-failure-recovery-drills.md)). The [example run](walkthrough.md) walks through them as a scenario.

1. A denied or expired approval produces zero dispatch events.
2. An offline device stays `queued` and revalidates scope and expiry before dispatch on reconnect.
3. A duplicate dispatch ID never causes a second side effect.
4. Timeouts, denials, and missing evidence never become a success summary.
5. The mobile UI reconnects and reconciles against persisted state without losing the operator's decision.

See the [open-source shortlist](tooling.md) for external tools under evaluation.
