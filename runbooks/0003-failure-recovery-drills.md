# Runbook 0003: Failure-Recovery Drills

- **Owner / Track:** `pmo` | `hermes`
- **Target Host(s):** Mac Studio (hub), MacBook (worker)
- **Last Verified:** 2026-12-22 (online SQLite WAL backup + hub readiness + pytest failover/recovery drills verified)

## Purpose

Validate that Hermes degrades safely under the three failure modes documented in [architecture.md](../docs/architecture.md): worker disconnect, agent quota exhaustion, and mid-run hub restart.

## Prerequisites

- Hub running (`./start.sh`) and at least one test project registered under `ALLOWED_PROJECT_ROOTS`.
- A recent online SQLite backup available before running Drill 3.

## Procedure

### Drill 1: Worker Node Disconnect

1. Stop `node_agent.py` on the worker (or pause Tailscale on the worker).
2. Send `POST /chat/send` with `node_id` set to that worker.
3. **Expected:** The hub returns a clear upstream/unreachable error (`502`/`503`) or marks the queued job unresolved—it must **never** silently fall back to another machine's checkout or report success.

### Drill 2: Quota Exhaustion & Failover

1. Trigger or simulate a `LIMIT_MARKERS` response from the primary agent in `coordinate` mode.
2. **Expected:** `chat_engine.py` adds the agent to `EXHAUSTED`, fails over to the next eligible agent in priority order, and reports which agent actually completed the turn.
3. Verify `DELETE /chat/history` (or hub restart) clears `EXHAUSTED`.

### Drill 3: Mid-Run Hub Crash & SQLite WAL Restore

1. Start a multi-step turn or checklist run, then terminate `uvicorn` (`kill -9 <pid>`) mid-flight.
2. Restart the hub with `./start.sh`.
3. **Expected:** SQLite WAL recovers cleanly; any in-flight job with an unknown outcome stays marked unresolved/interrupted and is **not** blindly replayed.
4. Practice restoring the latest online SQLite backup to a scratch path and verifying integrity with `PRAGMA integrity_check;`.

## Verification

- All three drills produce the expected evidence and state transitions without manual database edits.
- `./scripts/run_tests.sh` passes after completing the drills.

## Rollback / Recovery

If a drill leaves test artifacts in `history.jsonl` or a scratch worktree, clear the test worktree via **Discard** in the PWA and reset test history with `DELETE /chat/history`.
