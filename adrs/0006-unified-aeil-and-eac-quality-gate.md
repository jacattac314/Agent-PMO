# 0006: Unified AEIL Quality Gate and EAC Governance

- **Status:** Accepted
- **Date:** 2026-12-21
- **Tracks:** `hermes` | `pmo`

## Context

Quality verification evolved across three separate prototypes: Heartbeat's two-fix stop and reviewer pass, a standalone Model Y AEIL runner with durable retry budgets and SHA-256 manifests, and an hourly GitHub PR/CI/independent-review assurance gate (`assurance/`). Keeping them disconnected leaves projects without one consistent quality gate between execution and the persistent system of record.

## Decision

- Standardize the **AEIL Autonomous Quality Gate** (`hermes/aeil.py`) around the 7-step feedback loop: `Implement -> Test -> Independent audit -> (Correct -> Retest)* -> Verify -> Checkpoint`.
- Enforce strict role separation (`auditor_agent != implementer_agent`) and anchor each verified attempt in **EAC** (`hermes/eac.py`: blind proposal commitment, deterministic test evidence, independent challenge, deterministic decision outside the model).
- Persist bounded retry budgets and checkpoints in SQLite WAL, write immutable per-attempt `manifest.sha256` files verified on re-entry, and append tamper-evident SHA-256 hash-chained entries to `audit_log`.
- Retain `assurance/` (`assurance/collector.py`, `assurance/gate.py`, `assurance/history.py`) as the fail-closed GitHub PR/CI/independent-review gate feeding into the same persistent system of record.

## Alternatives Considered

- **Let the implementing agent self-verify:** Fast, but violates independence and allows silent test weakening.
- **Keep domain-specific AEIL scripts separate per project:** Causes duplicated locking, retry-budget, and manifest logic.

## Consequences

- **Positive:** Every project inherits bounded retries, independent audit, tamper-evident manifests, and explicit operator-approval boundaries (`review != approval`).
- **Negative / Trade-offs:** Domain-specific engineering workers (such as CAD/STL geometry verification) plug in via adapter callbacks rather than custom loops.
