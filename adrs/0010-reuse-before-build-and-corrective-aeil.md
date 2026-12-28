# 0010: Reuse Before Build and Mandatory Autonomous Corrective AEIL

- **Status:** Proposed (branch `feat/aeil-corrective-consolidation`; pending owner merge approval)
- **Date:** 2026-12-28
- **Tracks:** `hermes` | `pmo`
- **Related:** [ADR 0002](0002-subscription-first-agent-routing.md), [ADR 0003](0003-hub-and-spoke-tailnet-topology.md), [ADR 0004](0004-policy-gate-outside-the-model.md), [ADR 0006](0006-unified-aeil-and-eac-quality-gate.md), [ADR 0007](0007-vendor-neutral-provider-and-antigravity-adapter.md), [ADR 0008](0008-sandboxed-execution-and-oss-integrations.md), [Consolidation and Migration Register](../docs/architecture/CONSOLIDATION-AND-MIGRATION-REGISTER.md)

## Context

Two operational gaps surfaced during Hermes architecture consolidation:

1. **Non-execution and verification loops:** Prompt-level instructions alone do not prevent agents from repeating plans, proposing unsafe/unauthorized actions, claiming completion without functional diffs or test runner counts, bypassing self-review checks via model aliases (`codex` vs `gpt`), duplicating work across concurrent workers, or losing state on restart.
2. **Reuse-before-build evaluation:** Before extending custom Hermes infrastructure further, existing modules had to be audited against external open-source candidates (`OpenHands/OpenHands`, `OpenHands/software-agent-sdk`, `OpenHands/automation`, `SakanaAI/AI-Scientist-v3`, `SakanaAI/AI-Scientist-v2`, and `razor-ai/co-scientist`) and foundational agent research without violating Hermes's `$0` operating cost, Python `>=3.10` compatibility, single-hub SQLite WAL architecture, exact-command WebAuthn authorization, or MIT license compatibility.

## Decision

Adopt **Approach 3 (Selective Adapter + Clean-Room Programmatic Corrective State Machine)**:

1. **Opt-in OpenHands SDK adapter (`hermes/openhands_adapter.py`):** Expose OpenHands (`openhands-sdk==1.73.1`, MIT) strictly as an optional `pyproject.toml` extra (`python_version >= '3.12'`) behind `AgentProvider`, enforcing `PolicyEngine` pre-checks, `clean_env()`, loopback local LLM defaults (`ollama/qwen3:30b` at `127.0.0.1:11434`), mode-scoped tool allowlists (`plan` read-only vs `execute` verified linked git worktree), no `--allow yolo`, and `live_verified=False` until hardware verification.
2. **Methodology-only reuse for experimentation and hypothesis generation:** Adapt Agentic Scientist v3 (`Apache-2.0`) multi-arm ablation rubrics in `hermes/experiment_harness.py` (rejecting upstream `--allow yolo` and inherited metered APIs) and Co-Scientist (`arXiv:2502.18864`) blind generation, proximity deduplication, reflection hard gates, pairwise tournament tie-breaking, and failure-memory evolution in `hermes/corrective.py`. Reject `SakanaAI/AI-Scientist-v2` code due to its non-OSI license (`NOASSERTION`, Responsible AI Source Code License v1.1).
3. **Programmatically enforced corrective AEIL state machine (`hermes/corrective.py`):** Enforce `DETECTED -> PROPOSED -> RANKED -> SELECTED -> EXECUTING -> TESTING -> REVIEWING -> VERIFIED -> CHECKPOINTED`, backtracking `FAILED -> NEXT_ELIGIBLE_OPTION -> EXECUTING`, and evidenced `BLOCKED -> ESCALATED` in SQLite WAL with atomic `BEGIN IMMEDIATE` leases, fencing epochs, crash recovery, two-consecutive-incomplete infrastructure recovery priority, `EACSession` blind commitments, `AEILGate` SHA-256 manifests, and `assurance/run_ledger.py` persistence.
4. **No premature deletion or duplicate schedulers:** Retain `hermes/execution/*` and `archive/` intact until Stage-2 replacements pass equivalent regression, security, and integration checks. Keep `HeartbeatScheduler` as the sole opt-in scheduler and SQLite WAL as the sole system of record.

## Alternatives Considered

- **Approach 1 — Full upstream replacement (`OpenHands` + `automation` + `AI-Scientist-v3` runtime):** Rejected (weighted score `41.15 / 100`). Introduces Node 24/Electron UI duplication, Postgres/Cloud SQL competing system of record, duplicate cron scheduler, Python 3.12 lock-in, metered `litellm`/`anthropic`/`openai` API dependencies, unrestricted `--allow yolo` execution, and breaks `hermes_exec` exact-command WebAuthn approvals.
- **Approach 2 — Prompt-only corrective policy with existing `AEILGate`:** Rejected (weighted score `66.55 / 100`). Retains `AEILGate`'s `cross_platform_file_lock` for same-`job_key` concurrency, but leaves transition skipping, fabricated test prose, doc-only diffs, and crash state loss unguarded (confirmed in the independently graded 30-task pilot: `3` unsupported claims in Arm A and `5` in Arm B vs `0` in Arm C).

## Consequences

- **Positive:** Keeps core `hermes-pmo` zero-dependency (`dependencies = []`) and Python `>=3.10` compatible, closes verified enforcement gaps in the independently graded deterministic 30-task pilot (`9/10` verified completion, `0` unsupported claims, `0` unauthorized actions, `0.0` duplicate rate, `1.0` fresh-instance crash recovery rate), and establishes a complete 68-module migration register with rollback safety.
- **Negative / Trade-offs:** Higher per-iteration token usage (`26,800` estimated tokens in Arm C vs `22,400` in Arm A / `18,000` in Arm B) due to 3-option generation, backtracking retries, and independent review. Live OpenHands execution remains disabled (`live_enabled=False`) pending explicit SDK installation on Python `>=3.12` hardware and audited tool binding. Pilot results come from deterministic synthetic fault injection (`pilot_only=True`), not live multi-model benchmarks; scoring weights (`35/25/20/10/10`) are initial experimental parameters requiring outcome-based calibration.
