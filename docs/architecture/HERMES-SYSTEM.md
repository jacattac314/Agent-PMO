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

## v1.4 checkpoint — 2026-12-25 (Multi-Agent Shared Intelligence Layer)

Added canonical shared persistent memory files (`AGENTS.md`, `MEMORY.md`, `STATE.json`, `DECISIONS.md`, `RESEARCH.md`, `HANDOFF.md`, `FAILURES.md`, `evidence/`) and a zero-dependency SQLite WAL + FTS5 knowledge service (`assurance/knowledge_store.py`) exposed through a stdlib MCP JSON-RPC 2.0 server (`assurance/knowledge_mcp.py`).

```mermaid
flowchart TD
 C[Claude] --> M[Shared Intelligence Layer: assurance/knowledge_mcp.py]
 G[Gemini] --> M
 O[ChatGPT] --> M
 M --> K[SQLite WAL + FTS5 Store: assurance/knowledge_store.py]
 K --> P[Persistent Memory: MEMORY.md, STATE.json, DECISIONS.md, evidence/]
 K --> E[EAC Blind Sessions & Deterministic Evidence Scoring]
 K --> T[Atomic Task Leases, Checkpoints & Handoffs]
 E --> Q[AEIL Gate: assurance/gate.py + collector.py]
 Q --> R[GitHub PR Workstream & Independent Review]
```

- **Implemented and locally tested (30/30 unittest, hygiene pass):** structured memory with provenance, deduplication, append-only version history, automatic contradiction detection, exact + FTS5 + lexical/trigram semantic retrieval, EAC blind proposals and self-review/ballot-stuffing rejection, deterministic evidence-first scoring, atomic SQLite task leases, resumable checkpoints, structured handoffs, reevaluation queue, and MCP stdio CLI roundtrip.
- **Proposed / pending:** live multi-client MCP registration across Claude, Gemini, and ChatGPT; independent adversarial review of this checkpoint; live GitHub evidence collector integration; convergence with PR #6 (`assurance/run_ledger.py`), PR #7 (`hermes/mcp_hub.py`), and PR #8 (`fix/remove-tailnet-hostname`).
- **Blocked:** merging `main` into PR #3 is held until PR #8 removes the leaked Tailscale hostname from `main`.


## v1.5 checkpoint — 2026-12-28 (Deterministic execution controller)

The hosted scheduler marks reports complete even when engineering is incomplete.
The latest observed run reported no dispatch, tests or new commit. PR #6 is closed;
PR #3 remains the active assurance workstream. Do not recreate the retired ledger.

```mermaid
flowchart TD
    H[Existing heartbeat] --> C[Host execution controller: locally tested]
    C --> J[Atomic execution claim and project hold]
    J --> P[Exact-action policy: host adapter required]
    P -->|authorized| T[Registered dispatch: host adapter required]
    P -->|denied| E[Durable escalation]
    T --> R[Receipt-bound independent readback: adapter required]
    R --> V[AEIL gate: exact commit, tests, diff, review]
    V -->|verified| S[Release hold and record checkpoint]
    V -->|safe distinct retry| P
    V -->|unknown or exhausted| E
    E -->|uncertain effects| J
```

Implemented and locally tested: `assurance/execution_controller.py` mandates
registered tool invocation after exact-action authorization, limits execution to two
distinct attempts, verifies independently supplied receipt-bound evidence, rejects
stale or unrelated evidence, and persists atomic execution claims/project holds.
Unknown effects block subsequent hourly runs until trusted reconciliation.
Escalation is durable; notification delivery is separately reported.

Local regression: 48/48 assurance tests passed (30 baseline, 18 new). An independent
reviewer reran 48/48 and additionally verified cross-hour timeout and concurrent
dispatch prevention. Independent GitHub review and exact-head CI are pending at
publication. The execution claims are not a second hourly metrics ledger.

**Not deployed:** the hosted automation has no demonstrated programmatic connection
to this controller. The host must own policy and tool registry, canonical project
identity, adapter deadlines/fencing, independent baseline-to-head GitHub receipts
and actual test counts, reconciliation (including confirmed worker termination), and
notification delivery/readback. A crash between durable escalation and notification
may leave delivery pending; a host should reconcile pending notifications. No private
device access, new scheduler, installation, spending, or merge.
