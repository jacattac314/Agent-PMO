# Workforce and execution roadmap — 2026-12-22
Status: owner-directed roadmap; integrations not verified.
## Goal
Hermes is the executive orchestrator of a personal autonomous delivery organization. Separate planning, execution, independent assurance and continuous improvement. Supervisor measures failures, changes approach and measures outcomes. Asana tracks work, GitHub tracks code/evidence, durable storage tracks execution.
## Agent roster
Hermes (orchestrator); Claude (architecture/engineering); GPT/Codex (implementation/testing); Gemini/Antigravity (research/engineering); Grok (research/challenge); Muse (creative); local AI (private processing). OpenHands and Devin are optional candidate execution agents, not connected or approved for spending. Select by measured capability, availability, cost and task fit.
## Infrastructure patterns (not additional agents)
P0 Temporal: durable execution, idempotent retries, recovery.
P0 LangGraph: persistent checkpoints and state.
P0 OpenHands/Devin: isolated execution workspaces.
P0 Claude Code: mandatory test hooks and permission enforcement.
P1 AutoGen: independent review and challenge.
P1 Codex: bounded parallel work.
P2 CrewAI: capability-based delegation.
References: https://docs.temporal.io/ ; https://docs.langchain.com/oss/python/langgraph/overview ; https://docs.crewai.com/ ; https://devin.ai/ ; https://github.com/microsoft/autogen ; https://openai.com/codex/ ; https://code.claude.com/docs/ ; https://github.com/All-Hands-AI/OpenHands
## Next heartbeat ROADMAP-EXEC-01
Reconcile SUP-001: implement assurance/run_history.py and tests/test_assurance_run_history.py, at least six actual tests including restart, duplicates, escalation and verified reset. Prefer existing Python/SQLite; verify official contracts and licenses before dependencies. Publish on isolated PR branch, verify diff/readback and exact-head CI, independent review or explicitly pending. Record baseline, correction, measured outcome and next action in roadmap and Asana. No documentation-only success.
## Acceptance and constraints
Three consecutive verified iterations, then target >=90% verified success over 24 hours and seven days sustained improvement. These are targets, not achieved results. No main merge, spending, device installation, secrets, weakened tests or duplicate scheduler. Private Mac execution, independent evidence collection, live integrations and autonomous recovery remain unverified. Resume checkpoints and notify only meaningful verified progress or new blockers.

## 2026-12-22 — ROADMAP-EXEC-01 / SUP-001
Durable SQLite run history published in `assurance/run_history.py` with eight locally passing regression tests (0.057 s). Baseline: missing ledger; now persistent observations, duplicate rejection, rolling rate and escalation. Independent review, exact-head CI and trusted evidence collector remain pending. The ledger accepts externally verified observations; it does not authenticate them. Next: bind exact-commit evidence to ledger recording and test same-second ordering. No live worker or scheduler changes.
```mermaid
flowchart LR
 E[EAC: proposed] --> Q[AEIL gate: implemented]
 Q --> V[Independent evidence collector: pending]
 V --> L[SQLite run ledger: implemented and locally tested]
 L --> H[Hermes escalation: integration pending]
```

## 2026-12-23 — Run ledger ordering fix
`assurance/run_history.py` stored whole seconds, so runs in the same second were ordered by ID and a newest passing run could still trigger escalation. Times are now kept to the microsecond, ties use recording order, and existing files are upgraded once on opening. An upgraded run keeps its whole-second time, so replaying it with a fractional time is a conflict. Seven tests added (15 for this ledger); four failed before the fix. Still pending: independent review, a trusted evidence collector, and a caller that records real runs.
