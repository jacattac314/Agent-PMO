# Consolidated Project Knowledge (`MEMORY.md`)

Canonical knowledge inventory consolidated from accessible repository state (`jacattac314/Agent-PMO`, `main` + PR #3 + open PR metadata #1–#10) and accessible local Gemini/Antigravity planning artifacts.

> **Access Boundary Disclosure:** Gemini inspected `jacattac314/Agent-PMO` (git history, branches, PR metadata/diffs) and one prior local Antigravity planning artifact on this workstation. Gemini does **not** have access to Claude's private chat logs, ChatGPT's conversation history, live Asana workspace records, or remote devices. Private device details and raw transcripts are intentionally excluded from this public repository.

## Record Schema

Every record tracks: `ID`, `Topic Key`, `Kind`, `Claim`, `Source`, `Agent`, `Timestamp (UTC)`, `Confidence`, `Status`, `Dependencies`, and `Evidence`. Contradictory claims are preserved rather than silently overwritten.

## Product Requirements and Owner Preferences

| ID | Topic Key | Claim | Source | Agent | Timestamp | Confidence | Status | Dependencies | Evidence |
| --- | --- | --- | --- | --- | --- | --- | --- | --- | --- |
| `K-0001` | `product.vision` | Hermes is a personal, local-first AI Delivery Manager ("intent-in, verified-work-out") with a single calm Mission Control screen (`/home`), policy checks outside the model, and operator-approved merges. | `README.md` | gemini | 2026-12-25T20:55:00Z | 0.98 | verified | none | `README.md`, `docs/architecture.md` |
| `K-0002` | `owner.cost_routing` | Prefer subscription-first official CLIs (`claude`, `codex`, `gemini`) with API keys stripped (`clean_env()`) and local Apple Silicon models (`qwen3:30b` at `$0` marginal cost) for Attempt 1; no unauthorized spending. | `adrs/0002-subscription-first-agent-routing.md` | gemini | 2026-12-25T20:55:00Z | 1.00 | verified | `K-0001` | `adrs/0002-subscription-first-agent-routing.md` |
| `K-0003` | `owner.security_boundary` | Every consequential action passes deterministic policy checks outside the model; a model reply or agent review is never operator approval; merges always require explicit operator approval. | `adrs/0004-policy-gate-outside-the-model.md` | gemini | 2026-12-25T20:55:00Z | 1.00 | verified | `K-0001` | `adrs/0004-policy-gate-outside-the-model.md` |
| `K-0004` | `owner.public_hygiene` | Public repo `jacattac314/Agent-PMO` must never contain `.env` files, secrets, real `*.ts.net` hostnames, Tailscale CGNAT IPs (`100.64.0.0/10`), personal contact details, or raw private transcripts. | `SECURITY.md` | gemini | 2026-12-25T20:55:00Z | 1.00 | verified | none | `SECURITY.md`, `scripts/check_repo_hygiene.py` |

## Architecture and Technical Specifications

| ID | Topic Key | Claim | Source | Agent | Timestamp | Confidence | Status | Dependencies | Evidence |
| --- | --- | --- | --- | --- | --- | --- | --- | --- | --- |
| `K-0005` | `arch.topology` | Hub-and-spoke topology over a private Tailscale tailnet: Mac Studio hub (`127.0.0.1:8765`, Tailscale Serve `:8443`), SQLite WAL single source of truth, worker nodes (`node_agent.py` on `:8766`), iPhone operator surface only. | `adrs/0003-hub-and-spoke-tailnet-topology.md` | gemini | 2026-12-25T20:55:00Z | 1.00 | verified | `K-0003` | `adrs/0003-hub-and-spoke-tailnet-topology.md` |
| `K-0006` | `arch.eac_aeil` | EAC (Evidence-Anchored Consensus) requires blind independent proposals, adversarial challenge by an independent agent, and deterministic evidence-first decisions; AEIL enforces test, independent audit, fix, retest, verify, checkpoint, reevaluate. | `docs/architecture/EAC-AEIL.md`, `docs/architecture/HERMES-SYSTEM.md` | gemini | 2026-12-25T20:55:00Z | 0.95 | verified | `K-0003` | `docs/architecture/EAC-AEIL.md`, `assurance/gate.py` |
| `K-0007` | `arch.run_ledger_canonical` | Owner selected `assurance/run_ledger.py` (PR #6) as the single canonical run ledger, superseding `assurance/run_history.py` (removed from PR #3 on 2026-12-23). | `docs/architecture/WORKFORCE-AND-EXECUTION-ROADMAP.md` | gemini | 2026-12-25T20:55:00Z | 1.00 | verified | `K-0006` | PR #3 commit `1ed3584` |
| `K-0008` | `arch.shared_knowledge_service` | Vendor-neutral SQLite WAL + FTS5 knowledge service (`assurance/knowledge_store.py`) with stdlib JSON-RPC 2.0 MCP server (`assurance/knowledge_mcp.py`) provides shared memory, contradiction detection, EAC blind sessions, atomic task leases, checkpoints, and handoffs with zero third-party dependencies. | `assurance/knowledge_store.py`, `assurance/knowledge_mcp.py` | gemini | 2026-12-25T21:10:00Z | 0.95 | locally_tested | `K-0006`, `K-0007` | `evidence/2026-12-25-gemini-shared-knowledge-verification.json` |

## Implemented vs. Proposed Functionality

| ID | Topic Key | Claim | Source | Agent | Timestamp | Confidence | Status | Dependencies | Evidence |
| --- | --- | --- | --- | --- | --- | --- | --- | --- | --- |
| `K-0009` | `impl.assurance_pr3` | PR #3 (`architecture/antigravity-v1-2`) implements `assurance/gate.py`, `assurance/collector.py`, `assurance/history.py`, `assurance/research_intake.py`, `assurance/knowledge_store.py`, and `assurance/knowledge_mcp.py`, all covered by `tests/test_assurance_*.py` in `.github/workflows/development-assurance.yml`. | `assurance/`, `tests/` | gemini | 2026-12-25T21:10:00Z | 1.00 | locally_tested | `K-0008` | `evidence/2026-12-25-gemini-shared-knowledge-verification.json` |
| `K-0010` | `impl.sibling_prs` | Ten open PRs (`#1`–`#10`) plus branch `claude/one-hermes` exist across `jacattac314/Agent-PMO`, covering policy/evidence gates (`#1`), Model Y AEIL runner (`#2`), Antigravity architecture/assurance (`#3`), execution controller (`#4`), 7-layer platform (`#5`), Asana delivery controller + `run_ledger.py` (`#6`), OSS/FastMCP/Rego/DAG/DBOS upgrades (`#7`), Tailscale hostname hygiene fix (`#8`), `hermes_exec` Face ID runner (`#9`), and Remote Control MVP (`#10`). | GitHub PR list (`gh pr list`) | gemini | 2026-12-25T20:55:00Z | 1.00 | verified | none | `gh pr list` 2026-12-25 |
| `K-0011` | `impl.hermes_v2_main` | Partial `hermes_v2/` files (`app_main.py`, `checklist.py`, `heartbeat.py`, `storage.py`, `static/`, `ios/HermesApp/`) were committed to `main` (`9d8c923`), but modules required by its full pytest suite (such as `chat_engine`) are absent from the public repo, so full `hermes_v2` pytest cannot run directly from `Agent-PMO`. | `git:main:9d8c923`, PR #8 body | gemini | 2026-12-25T20:55:00Z | 0.98 | verified | `K-0004` | `git ls-tree main hermes_v2/`, PR #8 description |
| `K-0012` | `proposed.antigravity_adapter` | Live authenticated Antigravity CLI/SDK/MCP execution, independent GitHub evidence fetching, and automated multi-model MCP client wiring remain proposed/unverified in live operation. | `docs/architecture/HERMES-SYSTEM.md` | gemini | 2026-12-25T20:55:00Z | 0.95 | proposed | `K-0006` | `docs/architecture/HERMES-SYSTEM.md` |

## Known Contradictions (Preserved for Resolution)

| ID | Topic Key | Conflicting Claims | Status | Supporting Evidence |
| --- | --- | --- | --- | --- |
| `C-0001` | `repo.public_vs_private_code` | `README.md` and `SECURITY.md` state `overseer/hermes_v2/` lives exclusively in a private repo, whereas `main` (`9d8c923`) contains partial `hermes_v2/` implementation files and PRs `#5`–`#10` add full `hermes/` and `hermes_exec/` packages to the public repo. | open | `SECURITY.md`, `git:main:9d8c923`, PRs `#5`–`#10` |
| `C-0002` | `docs.test_count_drift` | `README.md` badge reports `pytest 91/91 (local)`, `ROADMAP.md` reports `102/102`, and prior local walkthrough notes reported `99` or `100` passing tests on private `overseer/hermes_v2` — none reproducible in public CI. | open | `README.md`, `ROADMAP.md`, PR #3 `README.md` owner-reported wording |
| `C-0003` | `arch.package_consolidation` | Multiple parallel package roots exist across open PRs (`hermes_v2/` on `main`, `hermes_controller/` in PR #4, `hermes/` in PRs #5/#6/#7 and `claude/one-hermes`, `hermes_exec/` in PR #9, `assurance/` in PRs #3/#5/#6). Consolidation strategy is not yet merged to `main`. | open | `gh pr list`, `origin/claude/one-hermes` |
| `C-0004` | `arch.mcp_overlap` | PR #7 introduces `hermes/mcp_hub.py` (4 policy-gated execution/read tools) while PR #3 introduces `assurance/knowledge_mcp.py` (shared multi-agent knowledge/EAC/task coordination MCP server). Both should be unified or composed cleanly once PRs converge. | open | `origin/feat/oss-plugin-upgrades:hermes/mcp_hub.py`, `assurance/knowledge_mcp.py` |
| `C-0005` | `ci.hygiene_and_lint_baseline` | `main` (`9d8c923`) contains a real Tailscale hostname in `hermes_v2/` (addressed by unmerged PR #8), and `adrs/0000-template.md` plus pre-existing Markdown files cause Link Check (`adrs/NNNN-title.md`) and Markdown Lint (11 errors) failures on `main` and PR #3. | open | GitHub Actions run `51350007982`, PR #8 |
