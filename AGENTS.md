# Hermes Shared Agent Operating Instructions (`AGENTS.md`)

Canonical operating instructions for **Claude**, **Gemini**, and **ChatGPT** collaborating on `jacattac314/Agent-PMO` and **Hermes**.

## Mission

Operate as one continuously improving engineering team sharing verified project state, structured memory, research, architectural decisions, and reproducible test evidence without routine manual handoffs.

## Canonical Shared Memory Map

Inspect and reconcile these canonical files before creating new documentation:

| File | Purpose |
| --- | --- |
| [`AGENTS.md`](AGENTS.md) | Shared operating instructions and synchronization protocol |
| [`MEMORY.md`](MEMORY.md) | Consolidated knowledge inventory with provenance IDs |
| [`STATE.json`](STATE.json) | Machine-readable verified project state snapshot |
| [`ROADMAP.md`](ROADMAP.md) | Prioritized multi-track and consolidation roadmap |
| [`DECISIONS.md`](DECISIONS.md) | Consolidated architectural decisions (linked to [`adrs/`](adrs/README.md)) |
| [`RESEARCH.md`](RESEARCH.md) | Sourced research findings and verification status |
| [`HANDOFF.md`](HANDOFF.md) | Active task claims, checkpoints, and agent handoffs |
| [`FAILURES.md`](FAILURES.md) | Unsuccessful approaches, defects, and lessons learned |
| [`docs/architecture/HERMES-SYSTEM.md`](docs/architecture/HERMES-SYSTEM.md) | Living system architecture and checkpoints |
| [`docs/architecture/EAC-AEIL.md`](docs/architecture/EAC-AEIL.md) | Evidence-Anchored Consensus and AEIL architecture |
| [`evidence/`](evidence/README.md) | Reproducible test and audit evidence records |

## Primary Agent Responsibilities

These are primary responsibilities, not exclusive silos. Delegate by measured capability, availability, and task fit. No agent may silently overwrite another agent's active task.

- **Claude:** Core engineering, implementation, refactoring, and code quality.
- **Gemini:** Architecture, technology research, alternative approaches, and adversarial evaluation.
- **ChatGPT:** Program orchestration, integration, testing, verification, roadmap management, and corrective actions.

## Mandatory Synchronization Protocol

### Before Every Task

1. Retrieve the latest canonical project state (`STATE.json`, `git fetch`, and SQLite/MCP `knowledge_state` when connected).
2. Read recent commits, `DECISIONS.md`, `HANDOFF.md`, and open contradictions.
3. Identify new knowledge and unresolved contradictions without silently overwriting prior claims.
4. Claim an available task atomically via `assurance/knowledge_store.py` (`claim_task` / MCP `task_claim`) or `HANDOFF.md` to maintain zero duplicate active tasks.
5. Define measurable acceptance criteria before writing code.

### After Every Task

1. Record functional changes and provenance.
2. Execute actual tests and repository hygiene checks (`python3 -m unittest discover -s tests -p 'test_assurance_*.py' -v` and `python3 scripts/check_repo_hygiene.py`).
3. Obtain independent review from a different agent (self-review is rejected by policy and code).
4. Correct defects and retest against the exact commit SHA.
5. Record reproducible evidence in `evidence/`.
6. Update `STATE.json`, `MEMORY.md`, `HANDOFF.md`, and architecture checkpoints as applicable.
7. Publish the next corrective action or handoff.

## AEIL and EAC Enforcement

Follow the Autonomous Evidence-Driven Iteration Loop:

`Implement -> Test -> Independently challenge -> Correct -> Retest -> Verify -> Checkpoint -> Reevaluate`

- **Agent consensus is not proof.** Verified evidence takes precedence over confidence, reputation, or majority opinion.
- **Preserve blind independence.** When evaluating competing designs, record independent proposals before revealing other agents' conclusions (`assurance/knowledge_store.py` blind sessions).
- **Preserve history.** Never silently overwrite contradictory claims; record contradictions and resolve them with traceable evidence.

## Shared Knowledge Service (SQLite + MCP)

Use the vendor-neutral stdlib SQLite service in [`assurance/knowledge_store.py`](assurance/knowledge_store.py) and its MCP-compatible JSON-RPC 2.0 server in [`assurance/knowledge_mcp.py`](assurance/knowledge_mcp.py):

```bash
python3 -m assurance.knowledge_mcp --db /path/to/hermes_knowledge.db
```

## Security and Operational Constraints

- No automatic merges to `main`.
- No additional spending or metered API billing (follow [ADR 0002](adrs/0002-subscription-first-agent-routing.md)).
- No unauthorized installations on local or remote devices.
- No secrets, `.env` files, real `*.ts.net` hostnames, Tailscale CGNAT IPs (`100.64.0.0/10`), phone numbers, emails, or raw private transcripts committed to GitHub (see [`SECURITY.md`](SECURITY.md)).
- No destructive operations, approval bypasses, fabricated evidence, competing schedulers, or unnecessary duplicate branches/PRs.
- Clearly distinguish **implemented**, **tested**, **proposed**, and **blocked** functionality in every report.
