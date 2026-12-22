# Changelog

All notable changes to the `Agent-PMO` repository are documented in this file.

The format is based on [Keep a Changelog](https://keepachangelog.com/en/1.1.0/).

## [Unreleased]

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
