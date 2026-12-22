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
