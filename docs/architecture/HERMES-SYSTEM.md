# Hermes System Architecture — v1.2

Status: proposed; private implementation and live Antigravity contracts unverified. Baseline v1.0: owner screenshot, 2026-12-21.

```mermaid
flowchart TD
 U[User experience: iPhone, Mac, Surface] --> G[Secure gateway: auth, encryption, routing]
 G --> H[Hermes: planning, portfolio, delegation, permissions, scheduler, memory]
 H --> E[EAC: blind proposals, evidence, challenge, deterministic decision]
 E --> A[Antigravity provider adapter: proposed]
 E --> D[Direct agents: Claude, Codex/GPT, Gemini, Grok, Muse, local]
 A --> W[Execution: Mac Studio, MacBook, Surface]
 D --> W
 W --> Q[AEIL: test, independent audit, correct, retest, verify]
 Q -->|failure| W
 Q --> S[GitHub, SQLite, evidence, audit logs]
 S --> H
```

## P0 Antigravity integration plan

1. Verify official CLI/SDK/MCP contracts, authentication, licensing, quotas and sandbox behavior before enabling live execution. References: <https://antigravity.google/> and <https://antigravity.google/docs/cli/headless/> (not reverified in this change).
2. Implement vendor-neutral provider interface: capabilities, plan, execute, cancel, health, structured evidence. Antigravity is optional; existing direct agents remain available.
3. Build injectable subprocess adapter with explicit argument allowlist, no shell, timeouts, bounded output, redacted logs and fail-closed permission checks. Test with fake runner before any live invocation.
4. Integrate with existing node_id routing, isolated worktrees and heartbeat; no competing scheduler. Keep authorization outside provider; no automatic merge or spending.
5. Register proposals and evidence with EAC; independent reviewer must not be the implementing agent. AEIL runs actual checks and records command, exit status, commit and diff.
6. Verify authenticated live execution on approved worker only; benchmark latency, reliability and quota failover. Do not claim integration until tested.

## Acceptance gates

- Mocked contract tests: successful dispatch, timeout, malformed output, denied permission, cancellation, redaction, failover and no shell injection.
- Live gates: verified CLI version and flags, sandbox enforcement, isolated repository, real test evidence, independent review. NOT RUN.
- Hourly: update diagram/status, preserve checkpoint, report functional diff, tests, commit and PR. Documentation-only updates are INCOMPLETE for engineering.

## Version history

- v1.0: owner seven-layer baseline.
- v1.1: optional Antigravity execution route proposed.
- v1.2: EAC governance, provider abstraction and explicit direct-agent fallback; plan only, no code or live tests.

## v1.3 checkpoint — 2026-12-22

Research intake implemented and published; eight isolated tests passed locally before publication. Independent review and exact-head CI pending. Private Mac code and live Antigravity execution remain unverified.

```mermaid
flowchart TD
 U[User experience] --> G[Secure gateway: unverified]
 G --> H[Hermes control plane]
 R[Research intake: implemented, locally tested] --> H
 H --> E[EAC: proposed]
 E --> A[Antigravity: proposed]
 E --> D[Direct agents]
 A --> W[Distributed execution: unverified]
 D --> W
 W --> Q[AEIL gate: evidence collector pending]
 Q -->|failure| W
 Q --> S[GitHub and SQLite]
 S --> H
```

See EAC-AEIL.md. Next: independent evidence collection and durable incomplete-run tracking. No new scheduler.

## 2026-12-22 — ROADMAP-EXEC-01 / SUP-001

Durable SQLite run history published in `assurance/run_history.py` with eight locally passing regression tests (0.057 s). Baseline: missing ledger; now persistent observations, duplicate rejection, rolling rate and escalation. Independent review, exact-head CI and trusted evidence collector remain pending. The ledger accepts externally verified observations; it does not authenticate them. Next: bind exact-commit evidence to ledger recording and test same-second ordering. No live worker or scheduler changes.

```mermaid
flowchart LR
 E[EAC: proposed] --> Q[AEIL gate: implemented]
 Q --> V[Independent evidence collector: pending]
 V --> L[SQLite run ledger: implemented and locally tested]
 L --> H[Hermes escalation: integration pending]
```

Superseded 2026-12-23: `assurance/run_ledger.py` (PR #6) replaces `run_history.py`. See [One run ledger](WORKFORCE-AND-EXECUTION-ROADMAP.md#2026-12-23--one-run-ledger).
