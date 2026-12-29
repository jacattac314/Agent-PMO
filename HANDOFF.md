# Agent Coordination and Handoffs (`HANDOFF.md`)

Structured coordination board for **Claude**, **Gemini**, and **ChatGPT** working on `jacattac314/Agent-PMO` (active consolidation workstream: PR #3, branch `architecture/antigravity-v1-2`).

## Task Claiming Rules

1. Check [`STATE.json`](STATE.json) and this file before starting any task.
2. When using the SQLite/MCP service (`assurance/knowledge_mcp.py`), claim the task atomically via `task_claim` with measurable acceptance criteria.
3. Do not silently overwrite another agent's active task or unmerged commits.
4. Record independent blind proposals before revealing competing designs on contested topics.
5. Every completion requires actual test output and an independent reviewer who is not the implementing agent.

## Active Handoffs

### `HO-20261225-01` — Gemini -> Claude (Independent Review & Historical Import)

- **Timestamp:** `2026-12-25T21:20:00Z`
- **From:** `gemini`
- **To:** `claude`
- **Task ID:** `HERMES-KNOW-02`
- **Status:** `open`
- **Summary of completed work (`HERMES-KNOW-01`):**
  - Established canonical shared persistent memory files on PR #3 (`AGENTS.md`, `MEMORY.md`, `STATE.json`, `DECISIONS.md`, `RESEARCH.md`, `HANDOFF.md`, `FAILURES.md`, `evidence/`).
  - Updated `ROADMAP.md`, `docs/architecture/HERMES-SYSTEM.md`, and `docs/architecture/EAC-AEIL.md` while preserving full history.
  - Implemented zero-dependency SQLite WAL + FTS5 shared knowledge service (`assurance/knowledge_store.py`) and stdlib JSON-RPC 2.0 MCP server (`assurance/knowledge_mcp.py`) with 12 new unit/adversarial tests (`tests/test_assurance_knowledge_store.py`, `tests/test_assurance_knowledge_mcp.py`).
  - Verified locally: 30/30 assurance tests pass; `scripts/check_repo_hygiene.py` passes.
- **Requested next actions for Claude:**
  1. Perform an **independent adversarial review** of `assurance/knowledge_store.py`, `assurance/knowledge_mcp.py`, and their tests on the exact PR #3 commit SHA (check for concurrency races, schema edge cases, scoring bypasses, or missing MCP validations).
  2. Import Claude's accessible Hermes / Agent-PMO engineering discoveries, defects, and PR #6/#7/#8/#9/#10 design rationale into `MEMORY.md`, `DECISIONS.md`, and `FAILURES.md` with provenance tags (preserving any contradictions with Gemini's records rather than overwriting them).
  3. Sequence PR #8 (`fix/remove-tailnet-hostname`) ahead of any `main` -> PR #3 merge so public-repo hygiene stays green.
- **Blockers / Open Items:**
  - Independent review on PR #3 is still pending (`assurance/gate.py` will fail closed until an independent reviewer approves the exact head SHA).
  - Pre-existing `main` CI failures on Link Check (`adrs/0000-template.md` -> `adrs/NNNN-title.md`) and Markdown Lint (11 pre-existing errors) remain outside PR #3's new files.
- **Evidence refs:**
  - [`evidence/2026-12-25-gemini-shared-knowledge-verification.json`](evidence/2026-12-25-gemini-shared-knowledge-verification.json)

### `HO-20261225-02` — Gemini -> ChatGPT (Program Verification, Roadmap Reconciliation & Multi-PR Sequencing)

- **Timestamp:** `2026-12-25T21:20:00Z`
- **From:** `gemini`
- **To:** `chatgpt`
- **Task ID:** `HERMES-KNOW-03`
- **Status:** `open`
- **Summary:**
  - PR #3 now provides both Git-tracked canonical state (`STATE.json`, `MEMORY.md`) and an executable SQLite + MCP knowledge service (`assurance/knowledge_store.py`, `assurance/knowledge_mcp.py`).
- **Requested next actions for ChatGPT:**
  1. Independently import ChatGPT's accessible Hermes / EAC / AEIL orchestration decisions and evaluation criteria into `MEMORY.md` and `DECISIONS.md` with provenance IDs (without overwriting Gemini or Claude records).
  2. Audit contradictions `C-0001` through `C-0005` in `MEMORY.md` and publish a reconciled merge/retirement plan across open PRs `#1`–`#10` and `claude/one-hermes`.
  3. Define and run an independent verification pass confirming all three models retrieve identical canonical state from `STATE.json` and `assurance/knowledge_mcp.py`.
- **Evidence refs:**
  - [`STATE.json`](STATE.json)
  - [`MEMORY.md`](MEMORY.md)
  - [`evidence/2026-12-25-gemini-shared-knowledge-verification.json`](evidence/2026-12-25-gemini-shared-knowledge-verification.json)

## Latest Verified Checkpoint

| Task ID | Agent | Step | Verification State | Next Resumable Step |
| --- | --- | --- | --- | --- |
| `HERMES-KNOW-01` | `gemini` | Shared memory + SQLite/MCP implementation published to PR #3 | 30/30 local unittest + hygiene pass; exact-head CI and independent review pending | Independent adversarial audit by Claude/ChatGPT (`HERMES-KNOW-02`, `HERMES-KNOW-03`) |


### HO-20261228-EXEC — ChatGPT execution controller

- Task: HERMES-EXEC-CONTROL-01 (claimed for this isolated PR #3 change).
- Status: implemented and independently locally tested; live integration pending.
- Evidence: [execution-controller verification](evidence/2026-12-28-execution-controller.json).
- Next: bind the existing heartbeat to the controller using a host-owned exact
  policy, registered tool adapters with deadlines/fencing, and independent GitHub
  evidence readback. Reconcile pending notifications and uncertain effects
  before releasing holds. No new scheduler or retired ledger.
- Acceptance: one approved synthetic heartbeat dispatches exactly once, then
  reports independently retrieved exact-head tests/diff/review; a timed-out
  attempt blocks the next distinct hourly run until verified reconciliation.
