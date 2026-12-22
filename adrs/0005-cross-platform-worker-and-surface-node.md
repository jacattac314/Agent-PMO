# 0005: Cross-Platform Worker Nodes (MacBook & Surface) with Shared Policy

- **Status:** Accepted
- **Date:** 2026-12-21
- **Tracks:** `hermes` | `pmo`

## Context

The Hermes target execution plane spans three worker surfaces: Mac Studio (primary hub + worker), MacBook (mobile macOS worker), and Surface (Windows worker). Earlier hub-to-worker code probed `/health`, but turn forwarding was not wired and worker locking/notifications assumed Unix-only primitives (`fcntl`, `osascript`, `launchd`).

## Decision

- Extend hub `POST /chat/send` and `NodeDispatcher` (`hermes/dispatcher.py`) with explicit `node_id` routing and Bearer-authenticated HTTP dispatch to worker daemons on `:8766`.
- Implement a single cross-platform worker daemon (`hermes/worker.py`) using `pathlib`, `shell=False` subprocesses, and cross-platform file locking (`fcntl` on macOS/Linux, `msvcrt` on Windows) so MacBook and Surface run the exact same contract.
- Evaluate the same deterministic `PolicyEngine` (`hermes/policy.py`) at both the hub and the worker (defense-in-depth), and enforce idempotency by `job_id` in worker SQLite WAL storage so duplicate dispatches never replay side effects.
- When a target worker is offline, persist the job as `queued` rather than silently switching checkouts; revalidate policy, project scope, and approval expiry on reconnect (`POST /nodes/{node_id}/flush`).

## Alternatives Considered

- **Separate PowerShell/Windows-only agent:** Duplicates policy and idempotency logic and increases drift between macOS and Windows workers.
- **Hub-only policy checks:** Faster, but a compromised or stale request reaching a worker would bypass local scope enforcement.

## Consequences

- **Positive:** One Python codebase covers Mac Studio, MacBook, and Surface; offline disconnects and duplicate deliveries are tested end-to-end across live HTTP nodes.
- **Negative / Trade-offs:** Windows workers still require Python 3.10+ and Tailscale (natively or via WSL2); hardware activation on physical MacBook and Surface remains an operational step ([Runbook 0002](../runbooks/0002-worker-bootstrap-and-token-rotation.md)).
