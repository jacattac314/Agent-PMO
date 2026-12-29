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

## v0.2 checkpoint — 2026-12-25 (Shared Knowledge EAC + AEIL Engine)

Implemented the executable EAC and shared-memory coordination core in `assurance/knowledge_store.py` and `assurance/knowledge_mcp.py` with 12 new unit/adversarial tests (30/30 total assurance tests passing locally; independent review and exact-head CI pending).

```mermaid
flowchart LR
 I[Independent Blind Proposals] --> R[Reveal Session]
 R --> A[Independent Adversarial Challenge]
 A --> S[Deterministic Evidence-First Scoring]
 S --> G[AEIL Assurance Gate]
 G --> K[Persistent Memory + Checkpoints]
 K --> RE[Continuous Reevaluation Queue]
```

- **Implemented and locally tested:** cryptographic blind proposal commitments (`blind` -> `revealed` isolation), self-review rejection, duplicate-evaluator ballot-stuffing rejection, deterministic evidence-first scoring (unverified consensus returns `insufficient_evidence`; verified counter-evidence overrides majority support), automatic contradiction detection without silent overwrite, atomic task ownership leases, durable checkpoints, and continuous reevaluation triggers.
- **Still pending:** independent adversarial review by Claude or ChatGPT on PR #3, exact-head GitHub Actions verification on this commit, and live multi-model MCP client integration.


## v0.3 checkpoint — 2026-12-28 (Execution enforcement)

The new host-owned execution controller invokes a registered tool only after
exact-action authorization. Worker prose cannot satisfy termination: receipt-bound
independent readback must pass the existing AEIL gate and supply exact-commit
test counts, baseline-to-head ancestry/diff and commit authorship verification.

```mermaid
flowchart LR
    A[Approved exact action] --> C[Atomic execution claim]
    C --> T[Trusted dispatch]
    T --> O[Independent receipt-bound observation]
    O --> G[AEIL evidence gate]
    G -->|verified| D[Checkpoint]
    G -->|safe distinct retry, max two| A
    G -->|unknown or exhausted| H[Durable escalation and hold]
```

48/48 assurance regression tests passed locally and in an independent rerun.
Independent probes confirmed simultaneous dispatch prevention and timeout
reconciliation across hourly run IDs. Live host adapters and GitHub exact-head
review/CI remain pending. The existing hourly ledger remains canonical.
