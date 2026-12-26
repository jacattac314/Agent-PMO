# ADR 0008: Sandboxed Worktree Execution and Pluggable Open-Source Integrations

- **Status:** Accepted
- **Date:** 2026-12-24
- **Related:** [ADR 0002](0002-subscription-first-agent-routing.md), [ADR 0003](0003-hub-and-spoke-tailnet-topology.md), [ADR 0004](0004-policy-gate-outside-the-model.md), [Open-Source Shortlist](../docs/tooling.md)

## Context

Hermes initially implemented nearly every control-plane subsystem directly on Python's standard library (`dependencies = []`). While that preserved portability and zero mandatory ops overhead, auditing the runtime surfaced four structural risks and leverage gaps:

1. **Git worktrees isolate files, not host secrets or egress:** CLI agents and agent-edited tests executed directly as the host macOS user could read `~/.ssh`, `~/.hermes_node_token`, or `.env*` before operator approval.
2. **Blind local-model execution:** Calling Ollama `/api/generate` without tool calling or schema-constrained planning capped `qwen3:30b` Attempt-1 pass rates and forced avoidable escalations to hosted subscriptions.
3. **Hardcoded policy, regex redaction, and naive parallel execution:** Hub/worker policy relied on hardcoded Python frozensets, parallel checklists lacked static file-conflict detection, and worktree merges lacked pre-approval conflict preflight and secret scanning.
4. **Shortlist drift:** `mlx-whisper` stalled in late 2025 while `mlx-audio` + `parakeet-mlx` became dramatically faster on Apple Silicon; `gitleaks` entered security-patches-only mode; DBOS Python gained native SQLite support; Microsoft `regopy` enabled in-process Rego v1 without a Go sidecar daemon.

## Decision

Keep core `hermes-pmo` zero-dependency (`dependencies = []`) while introducing clean, fail-closed, opt-in adapters for vetted open-source tools (exposed via `pyproject.toml` extras):

1. **OS/Process Sandboxing (`hermes/sandbox.py`):** Wrap worktree check commands and optional CLI executions in [Anthropic Sandbox Runtime (`srt`)](https://github.com/anthropics/sandbox-runtime) or macOS Seatbelt (`sandbox-exec`), confining writes to the active worktree + `/tmp`, denying reads on host secret paths, and failing closed when `HERMES_SANDBOX_MODE=strict` cannot find a sandbox runtime.
2. **Offline Pre-Merge Secret Scanning & Merge Preflight (`hermes/secret_scan.py`, `hermes/worktree.py`):** Run strictly offline secret scanning ([Kingfisher](https://github.com/mongodb/kingfisher) `--no-validate` / [Betterleaks](https://github.com/betterleaks/betterleaks) + deterministic built-in baseline) and `git merge-tree --write-tree` conflict preflight during `inspect_and_check()`, blocking `ready_for_approval` on any leak or conflict.
3. **In-Process Shared Rego Policy (`hermes/opa_policy.py`, `config/policy/hermes.rego`):** Plug Rego v1 into `PolicyEngine.external_evaluator` via Microsoft [`regopy`](https://github.com/microsoft/rego-cpp) (with `opa eval` fallback and fail-closed error handling) so hub and workers evaluate one tested bundle without an extra sidecar daemon.
4. **Policy-Gated MCP Gateway & Local Tool Loop (`hermes/mcp_hub.py`, `hermes/providers.py`, `config/skills/`):** Expose 4 bounded read/verify tools through `PolicyEngine` + `redact_text()` (mountable via [FastMCP](https://github.com/PrefectHQ/fastmcp) and callable directly by `LocalModelProvider` over loopback Ollama `/api/chat`), ship portable `SKILL.md` playbooks, and generate locked-down read-only external MCP configs (`github-mcp-server --read-only --lockdown-mode`, `context7` disabled on `@local` projects, `playwright-mcp` restricted to local `/preview/`).
5. **Conflict-Free DAG Waves, SQLite Durability, Warm Apple Silicon Voice, and Local OTel (`hermes/dag_planner.py`, `hermes/durable.py`, `hermes/voice.py`, `hermes/events.py`, `hermes/telemetry.py`):** Partition parallel worktree runs with `graphlib.TopologicalSorter` + static import analysis; isolate DBOS SQLite checkpoint state in `hermes_dbos.sqlite` (unpartitioned queues); add warm `mlx-audio` / `parakeet-mlx` + `ffmpeg` normalization with immediate temp-file cleanup; add `Last-Event-ID` SSE replay, W3C `traceparent` hub-to-worker correlation, and loopback-only OTLP export for `otel-desktop-viewer`.

## Alternatives Considered

- **Adopt Temporal / Langfuse / Docker Desktop as baseline:** Rejected — introduces multi-daemon cluster overhead and breaks ADR 0003 single-hub SQLite simplicity and macOS-native CLI execution.
- **Route hosted agents through LiteLLM / LangChain:** Rejected — conflicts with ADR 0002 subscription-first official CLI execution.
- **Run a standalone OPA Go sidecar:** Rejected — adds a localhost daemon failure mode on hub and every worker when `regopy` embeds Rego v1 in-process.

## Consequences

- **Positive:** Closes critical host-credential exposure during worktree checks, eliminates the 64KB subprocess pipe deadlock, raises local `qwen3:30b` capability at $0 marginal cost, prevents parallel worktree merge conflicts, and keeps every existing test passing with zero new mandatory dependencies.
- **Trade-offs:** Optional extras (`regopy`, `fastmcp`, `dbos`, `mlx-audio`, `srt`, `kingfisher`) must be installed explicitly on target Apple Silicon hardware before switching `HERMES_SANDBOX_MODE=strict` or enabling live Rego/DBOS modes.
