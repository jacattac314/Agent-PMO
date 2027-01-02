# Changelog

All notable changes to the `Agent-PMO` repository are documented in this file.

The format is based on [Keep a Changelog](https://keepachangelog.com/en/1.1.0/).

## [Unreleased]

## [2.2.0] - 2026-12-31

### Added
- **Zero-dependency repo config & `hermes init` (`hermes/kernel/config.py`, `hermes/cli/init_cmd.py`):** Auto-detects repo test commands, scaffolds `.hermes.toml`, gitignores `.hermes/`, and enforces fail-closed security guardrails (disallows `approve = "yes"`, `sandbox = "off"`, `exec`, symlinks, out-of-`.hermes/` paths, forbidden bypass CLI flags, and PR-branch config tampering).
- **Palantir Operational Ontology & Governed Actions (`hermes/kernel/ontology.py`, `hermes/policy/actions.py`, `hermes/cli/lineage_cmd.py`):** Append-only `OntologyStore` with 8 typed objects, 7 referential links, hub-isolated `Task → MergedCommit` lineage, deep secret redaction, POSIX `fcntl.flock` locking, and 5 fail-closed Governed Action Types.
- **Live Foundry Operations Console (`hermes console`, `hermes/hub.py`, `hermes/static/ops.html`):** Standalone Blueprint/Workshop `/ops` UI working without Asana, live `/api/ontology`, `/api/runs`, `/api/actions/evaluate` (with authoritative ontology anti-spoofing), and interactive governed `POST /api/runs/{task_id}/approve-merge` & `/discard` controls.
- **Reusable `hermes-verify` GitHub Action (`.github/actions/hermes-verify/action.yml`, `.github/workflows/hermes-verify.yml`):** Anti-test-weakening fresh-checkout verification plus diff-only secret scanning (`scan_diff_for_secrets` with quoted UTF-8 path support) and fail-closed base-ref resolution.
- **Packaging (`pyproject.toml`):** Bundled `hermes/static/*.html` via `[tool.setuptools.package-data]` and dogfooded `.hermes.toml` in `Agent-PMO`.

### Earlier Unreleased Notes
- **Remote Control MVP (`remote-control/`):** Claude Code permission settings, a read-only `devstat.py` device checker with tests, device notes, a launchd example, [ADR 0009](adrs/0009-remote-control-as-mvp-control-path.md) and [runbook 0006](runbooks/0006-remote-control-mvp.md).
- **Hermes Exec (`hermes_exec/`):** ask for a command by dictation, approve that exact command with Face ID, and hear the real result. Each approval is a passkey signature over the full command, works once and expires. "Open Safari" also shows a small live view of that window, which fades once the app is up.
- **Shared project memory (`AGENTS.md`, `knowledge/`):** Claude, Gemini and ChatGPT add one file per finding, with its source and evidence. A script generates `STATE.json` and `MEMORY.md`, shows disagreements, and refuses duplicate findings, tasks another agent holds, and private information.
- **Project memory as tools (`scripts/knowledge_mcp.py`):** Claude Code, Codex and Gemini CLI can read and add to the shared memory over MCP. It is based on Gemini's server in PR #3 and uses the same record files. Gemini's findings from PR #3 are now in the records.
- **Asana delivery controller:** Hermes takes approved tasks from one Asana project, delegates them, checks the commit itself, and saves the evidence back. See the [findings](docs/asana-delivery-findings.md) and [Runbook 0005](runbooks/0005-asana-delivery-controller.md).
- **Standing approval:** an operator can approve one kind of safe, reversible work in advance, with a daily limit and an automatic pause.
- **Mac setup:** `python3 -m hermes.connect` asks a few questions and installs the background service. Not yet run on a Mac.
- **Run ledger:** `assurance/run_ledger.py`, the first task delivered through the controller. It also counts runs since the last verified one and flags two in a row. It replaces `assurance/run_history.py` from PR #3.
- **Run recording:** the hub saves each finished attempt in the ledger, and checks GitHub every hour for what outside hourly automations really did. See `run_watches` in [Runbook 0005](runbooks/0005-asana-delivery-controller.md).
- **No idle hours:** the hub checks Asana every five minutes (`check_seconds`) and starts the next ready task as soon as one finishes. Approvals and daily limits are unchanged.
- **Handover:** when an agent reaches its limit, its work is kept and the next agent continues it. No agent reviews a change it worked on. See [Runbook 0005](runbooks/0005-asana-delivery-controller.md#when-an-agent-runs-out).

### Fixed
- **Asana tasks and hub jobs run the original tests too:** an agent can no longer pass a task, or have a job shown as ready for approval, by changing or deleting the tests that fail.
- **Hermes can check its own repository:** some tests start a sandbox, which cannot be done inside the one that checks run in. They now use the one they are in, and the Mac sandbox lets checks use `/dev/null` and local ports.
- **Any file name works:** files with accented or other special names, and files moved with `git mv`, can be committed and checked.
- **Seven review findings fixed:** the original tests must pass even if an agent changes them; stalls use up the retry limit; a task is not taken over while its tests run; one failing task no longer stops the loop; a failed commit keeps the work instead of deleting it; a job sent twice runs once; and hub jobs run in their project's folder.
- An agent's reply no longer counts as verification, and heartbeat alerts are now sent.
- Claude Code, Codex and the tests they write can no longer write, push or use the network outside their own copy. Antigravity and Gemini can plan and review but not edit. See [How agents stay in their copy](docs/execution-controller.md#how-agents-stay-in-their-copy).
- `GET /jobs` and `GET /approvals` need the operator token.
- A merge also stops and keeps the work if a commit leaves changes out, if Git cannot read the project, or if the project does not contain the work afterwards. The hub answers 409 with the reason.
- Hermes no longer hangs when it starts Codex with an open pipe as its input.

## [0.3.0] - 2026-12-22

### Added
- **Vision & Mission Control (`/home`):** Apple-meets-Linear landing page with Emerald Heartbeat hero card, cross-project prioritized queue, iOS touch drag-and-drop, inline task actions, 1-tap `Approve & Merge` / `Discard`, and `Completed` evidence inspection.
- **Goal Clarify → Enter-to-Launch:** `POST /goals/clarify` and `POST /goals/launch` endpoints for idea-to-execution with recommended top options.
- **Local-First Autonomous Builds & `qwen3:30b`:** Attempt 1 runs locally on `qwen3:30b` (`127.0.0.1:11434`), escalating to hosted CLIs on Attempt 2+ with local-only history privacy filtering.
- **5-Stage Debate Decision Engine:** Blind independent proposals, cross-examination, 5-criteria ranking (Impact, Feasibility, Effort, Risk, Evidence), 2-round cap with early convergence stop, and single expandable verdict.
- **Runtime Milestones:** SQLite FTS5 `GET /search`, `POST /chat/voice` (`mlx-whisper` adapter), `POST /projects/{project_name}/checklist/run-parallel`, and `node_id` worker forwarding (91/91 tests passing locally).

## [0.2.0] - 2026-12-22

### Added
- Open-source governance: `LICENSE` (MIT), `SECURITY.md`, `CONTRIBUTING.md`, `.gitignore`, `.editorconfig`, `.github/CODEOWNERS`, and Issue/PR templates.
- Automated CI/CD quality and hygiene gates (`.github/workflows/ci.yml`): Markdown linting, link checking (`lychee`), secret scanning (`gitleaks`), custom Tailnet/PII & index checker (`scripts/check_repo_hygiene.py`), and schema validation.
- Machine-readable contracts in `schemas/`: `openapi.yaml` (Hub `:8765` and Worker `:8766`), `checklist.schema.json`, and `nodes.schema.json`.
- Operational runbooks: `0002-worker-node-bootstrap.md`, `0003-failure-recovery-drills.md`, and `0004-heartbeat-pilot-operations.md`.

### Changed
- Aligned `docs/hermes-agent-v2.md` HTTP interface table with SSE (`/chat/events`, `/chat/runs/{id}/stream`) and sandboxed `/preview/` endpoints.
- Updated `README.md` with CI status badge and expanded repository map.

## [0.1.0] - 2026-12-21

### Added
- Initial public showcase for Agent PMO · Hermes: `README.md`, `ROADMAP.md`, `docs/` (`architecture.md`, `architecture.svg`, `hermes-agent-v2.md`, `walkthrough.md`, `voice-cli.md`, `tooling.md`), `adrs/` (`0001`–`0004`), and `runbooks/` (`0001`).
