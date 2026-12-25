# Architectural Decision Log (`DECISIONS.md`)

Consolidated index of accepted and proposed architectural decisions for **Agent-PMO / Hermes**. Numbered long-form ADRs remain canonical under [`adrs/`](adrs/README.md).

## Accepted Decisions (Canonical ADRs & Owner Rulings)

| ID | Date | Status | Decision | Rationale | Evidence / Source |
| --- | --- | --- | --- | --- | --- |
| `DEC-0001` | 2026-12-20 | Accepted | Organize `Agent-PMO` around `README.md`, `ROADMAP.md`, `docs/`, `adrs/`, and `runbooks/`. | Gives both operators and agents a git-tracked, offline-readable source of truth. | [ADR 0001](adrs/0001-agent-pmo-structure.md) |
| `DEC-0002` | 2026-12-21 | Accepted | Subscription-first agent routing via official CLIs (`claude`, `codex`, `gemini`) with API keys stripped (`clean_env()`), plus local Apple Silicon models (`qwen3:30b`) for routine/private work. | Prevents accidental metered API billing while keeping multi-model diversity and quota failover. | [ADR 0002](adrs/0002-subscription-first-agent-routing.md) |
| `DEC-0003` | 2026-12-21 | Accepted | Hub-and-spoke topology on a private Tailscale tailnet (Mac Studio hub, SQLite WAL single source of truth, worker nodes, iPhone operator-only surface). | Avoids distributed consensus complexity and keeps private state off public cloud infrastructure. | [ADR 0003](adrs/0003-hub-and-spoke-tailnet-topology.md) |
| `DEC-0004` | 2026-12-21 | Accepted | Enforce deterministic policy gates outside the model; bind approvals to exact action, project, device, and expiry; treat reviewer comments as non-approving. | Prevents prompt-injected or erroneous model outputs from authorizing irreversible side effects. | [ADR 0004](adrs/0004-policy-gate-outside-the-model.md) |
| `DEC-0005` | 2026-12-23 | Accepted (Owner Ruling) | Adopt `assurance/run_ledger.py` (PR #6) as the single canonical delivery run ledger; retire `assurance/run_history.py` from PR #3. | Separates workstreams cleanly and records unverified runs without maintaining two competing ledgers. | [WORKFORCE-AND-EXECUTION-ROADMAP.md](docs/architecture/WORKFORCE-AND-EXECUTION-ROADMAP.md), PR #3 commit `1ed3584` |

## Proposed Decisions (Pending Independent Review on PR #3)

| ID | Date | Status | Decision | Rationale | Evidence / Source |
| --- | --- | --- | --- | --- | --- |
| `DEC-0006` | 2026-12-25 | Proposed (Locally Tested) | Implement the Shared Multi-Agent Knowledge Service in stdlib Python + SQLite WAL + FTS5 (`assurance/knowledge_store.py`) with a stdlib JSON-RPC 2.0 MCP server (`assurance/knowledge_mcp.py`), introducing zero external dependencies. | Runs identically on any Python 3.12+ host or CI runner, enforces atomic task leases and EAC blind isolation in SQLite, and works both in-process and over MCP stdio for Claude, Gemini, and ChatGPT/Codex. | [`assurance/knowledge_store.py`](assurance/knowledge_store.py), [`assurance/knowledge_mcp.py`](assurance/knowledge_mcp.py), [`evidence/2026-12-25-gemini-shared-knowledge-verification.json`](evidence/2026-12-25-gemini-shared-knowledge-verification.json) |
| `DEC-0007` | 2026-12-25 | Proposed | Defer merging `main` into PR #3 until PR #8 (`fix/remove-tailnet-hostname`) merges to `main`. | Pulling current `main` (`9d8c923`) would re-introduce a real Tailscale hostname in `hermes_v2/` and violate public-repo hygiene (`SECURITY.md`). | PR #8 (`fix/remove-tailnet-hostname`), `scripts/check_repo_hygiene.py` |
| `DEC-0008` | 2026-12-25 | Proposed | Compose `assurance/knowledge_mcp.py` (shared memory & EAC) with PR #7's `hermes/mcp_hub.py` (policy-gated execution tools) behind one unified policy boundary once PRs converge. | Prevents fragmented MCP tool surfaces across agents while keeping execution tools strictly policy-gated outside the model. | `MEMORY.md` contradiction `C-0004` |
