# EAC–AEIL architecture v0.1

2026-12-22: research intake implemented in assurance/research_intake.py; eight isolated local regression tests passed before publication. Independent review and exact-head CI not yet verified.

```mermaid
flowchart LR
 R[Untrusted research] --> I[SQLite intake: validated and ranked]
 I --> P[Blind proposals: proposed]
 P --> C[Adversarial challenge: proposed]
 C --> X[Sandbox experiment: proposed]
 X --> V[Independent verification: proposed]
 V --> G[Existing assurance gate]
 G --> D[Persistent decision and reevaluation: proposed]
```

Implemented: HTTPS URL normalization, deduplication, timezone validation, deterministic priority, persistent records. No automatic execution or adoption.
Proposed: claim/evidence provenance, independent blind proposals, adversarial challenge, reproducible experiments, reputation, bounded escalation and continuous reevaluation.
Blocked: actual radar history retrieval; independent review not obtained. Existing gate validates supplied evidence but does not independently collect it. Next: durable incomplete-run counter and exact-commit evidence collector.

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

## 2026-12-28 — Mandatory Autonomous Corrective AEIL (v0.2)

Extended `hermes/aeil.py` with an optional `corrective_hook` and added `hermes/corrective.py`, `hermes/openhands_adapter.py`, and `hermes/experiment_harness.py` (see [ADR 0010](../../adrs/0010-reuse-before-build-and-corrective-aeil.md) and [Consolidation & Migration Register](CONSOLIDATION-AND-MIGRATION-REGISTER.md)).

- **Implemented & locally tested:** Programmatic transition enforcement (`DETECTED -> PROPOSED -> RANKED -> SELECTED -> EXECUTING -> TESTING -> REVIEWING -> VERIFIED -> CHECKPOINTED`, `FAILED -> NEXT_ELIGIBLE_OPTION -> EXECUTING`, `BLOCKED -> ESCALATED`), Co-Scientist proximity deduplication, hard security/auth/privacy/`$0` eligibility gates (including NaN/traversal/secret/command hardening), deterministic 35/25/20/10/10 scoring with pairwise tournament tie-breaker, fenced SQLite WAL leases with background heartbeat, fresh-instance crash recovery, two-consecutive-incomplete terminal-only infrastructure recovery gate, and independently graded 3-arm synthetic 30-task pilot (`Arm C`: `0.9` verified, `0` unsupported claims, `0` unauthorized actions, `0.0` duplicate rate, `1.0` interruption recovery).
- **Still pending / unverified:** Live multi-model blind proposals, live OpenHands SDK binding on Python `>=3.12` hardware, outcome-based recalibration of scoring weights, and second-account GitHub reviewer approval for verified automation hours.
