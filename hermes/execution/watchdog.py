"""Independent Watchdog: detects stalled agents, terminates hung workers, recovers restarts, and queues corrective actions."""
from __future__ import annotations

import os
import signal
import time
from typing import Any

from .db import ControllerDB

DEFAULT_STALL_TIMEOUT_SECONDS = 300.0
DEAD_WORKER_SECONDS = 5.0  # an agent that just finished gets this long to report it


def _pid_alive(pid: int | None) -> bool:
    if not pid or pid <= 0:
        return False
    try:
        os.kill(pid, 0)
        return True
    except OSError:
        return False


def _terminate_pid(pid: int | None) -> bool:
    if not pid or pid <= 0 or pid == os.getpid():
        return False
    if not _pid_alive(pid):
        return False
    try:
        os.kill(pid, signal.SIGTERM)
        return True
    except OSError:
        return False


class ExecutionWatchdog:
    """Independent watchdog that reclaims stalled/orphaned executions without competing with the scheduler."""

    def __init__(self, db: ControllerDB, *, stall_timeout_seconds: float = DEFAULT_STALL_TIMEOUT_SECONDS) -> None:
        self.db = db
        self.stall_timeout_seconds = float(stall_timeout_seconds)

    def sweep(self, *, now_ts: float | None = None) -> dict[str, Any]:
        """Inspect all 'running' executions; reclaim stalled/dead ones and record mandatory corrective actions."""
        now = float(now_ts if now_ts is not None else time.time())
        running_execs = self.db.list_executions(status="running", limit=100)
        reclaimed: list[dict[str, Any]] = []
        escalated: list[str] = []

        for ex in running_execs:
            age = now - float(ex["heartbeat_at"])
            pid = ex.get("worker_pid")
            pid_dead = pid is not None and age > DEAD_WORKER_SECONDS and not _pid_alive(pid)
            if age <= self.stall_timeout_seconds and not pid_dead:
                continue

            terminated = _terminate_pid(pid)
            reason = (
                f"Worker PID {pid} exited unexpectedly without finalizing execution."
                if pid_dead
                else f"Worker stalled for {int(age)}s (limit {int(self.stall_timeout_seconds)}s) with no heartbeat."
            )
            self.db.finish_execution(
                ex["run_id"],
                status="stalled",
                error=reason,
                evidence_gate_passed=False,
                evidence_reasons=[reason],
                now_ts=now,
            )

            task = self.db.get_task(ex["task_id"])
            if task and task["status"] == "running":
                used = int(task["corrective_attempts"])
                max_corr = int(task["max_corrective_attempts"])
                if used < max_corr:
                    strategy = f"watchdog_recovery_attempt_{used + 1}"
                    self.db.add_corrective_action(
                        task_id=task["id"],
                        source_run_id=ex["run_id"],
                        root_cause=reason,
                        strategy=strategy,
                    )
                    self.db.update_task(
                        task["id"],
                        status="queued",
                        corrective_attempts=used + 1,
                        last_error=reason,
                        next_corrective_action=f"Re-dispatch with bounded timeout after stall ({strategy}).",
                    )
                else:
                    self.db.update_task(
                        task["id"],
                        status="escalated",
                        last_error=reason,
                        next_corrective_action="Escalate to operator: worker repeatedly stalled across retry budget.",
                    )
                    escalated.append(task["id"])

            reclaimed.append(
                {
                    "run_id": ex["run_id"],
                    "task_id": ex["task_id"],
                    "reason": reason,
                    "terminated_pid": terminated,
                }
            )

        # Also check orphaned tasks marked 'running' with no active 'running' execution record
        active_task_ids = {ex["task_id"] for ex in self.db.list_executions(status="running", limit=100)}
        for task in self.db.list_tasks(status="running", limit=100):
            if task["id"] not in active_task_ids:
                reason = "Task left in 'running' state after controller interruption with no active execution."
                self.db.add_corrective_action(
                    task_id=task["id"],
                    source_run_id=None,
                    root_cause=reason,
                    strategy="restart_checkpoint_recovery",
                )
                self.db.update_task(
                    task["id"],
                    status="queued",
                    last_error=reason,
                    next_corrective_action="Resume cleanly in fresh isolated worktree from persisted task state.",
                )
                reclaimed.append({"run_id": None, "task_id": task["id"], "reason": reason, "terminated_pid": False})

        self.db.record_controller_heartbeat(
            status="idle",
            last_watchdog_at=now,
            note=f"Watchdog swept: reclaimed={len(reclaimed)} escalated={len(escalated)}",
            now_ts=now,
        )
        return {"reclaimed": reclaimed, "escalated": escalated, "checked_at": now}

    def recover_on_restart(self, *, now_ts: float | None = None) -> dict[str, Any]:
        """Recover interrupted executions/tasks immediately upon controller restart."""
        now = float(now_ts if now_ts is not None else time.time())
        recovered: list[str] = []
        for ex in self.db.list_executions(status="running", limit=100):
            reason = "Execution interrupted by controller restart before completion."
            self.db.finish_execution(
                ex["run_id"],
                status="interrupted",
                error=reason,
                evidence_gate_passed=False,
                evidence_reasons=[reason],
                now_ts=now,
            )
            task = self.db.get_task(ex["task_id"])
            if task and task["status"] == "running":
                self.db.add_corrective_action(
                    task_id=task["id"],
                    source_run_id=ex["run_id"],
                    root_cause=reason,
                    strategy="post_restart_recovery",
                )
                self.db.update_task(
                    task["id"],
                    status="queued",
                    last_error=reason,
                    next_corrective_action="Resume task in a clean worktree after restart.",
                )
                recovered.append(task["id"])
        return {"recovered_tasks": recovered, "recovered_count": len(recovered)}
