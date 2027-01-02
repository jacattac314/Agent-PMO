"""Persistent SQLite WAL task queue, execution history, corrective actions, Radar intake, and heartbeats."""
from __future__ import annotations

import hashlib
import json
import os
import sqlite3
import time
import uuid
from contextlib import contextmanager
from datetime import datetime, timezone
from pathlib import Path
from typing import Any, Iterator

from hermes.policy.execution import TransitionConflict, require_attempt, require_verified_evidence
from .provenance import validate_dispatch_context

DEFAULT_DB_PATH = Path.home() / ".overseer" / "hermes_controller.sqlite3"
ACTIVE_TASK_STATUSES = ("queued", "approval_required", "running")


def now_iso() -> str:
    return datetime.now(timezone.utc).isoformat(timespec="seconds")


def compute_dedupe_key(project_name: str, repo_path: str, title: str, source: str = "manual") -> str:
    raw = f"{source.strip().lower()}|{project_name.strip().lower()}|{Path(repo_path).expanduser().resolve()}|{' '.join(title.lower().split())}"
    return hashlib.sha256(raw.encode("utf-8")).hexdigest()[:24]


class ControllerDB:
    """Thread-safe, restart-durable SQLite WAL persistence layer for Hermes execution control."""

    def __init__(self, db_path: Path | str | None = None) -> None:
        raw = db_path or os.environ.get("HERMES_CONTROLLER_DB") or DEFAULT_DB_PATH
        self.db_path = Path(raw).expanduser().resolve()
        self.db_path.parent.mkdir(parents=True, exist_ok=True)
        self._ensure_schema()

    def _connect(self) -> sqlite3.Connection:
        conn = sqlite3.connect(str(self.db_path), timeout=20.0, isolation_level=None)
        conn.row_factory = sqlite3.Row
        conn.execute("PRAGMA journal_mode=WAL")
        conn.execute("PRAGMA synchronous=NORMAL")
        conn.execute("PRAGMA foreign_keys=ON")
        conn.execute("PRAGMA busy_timeout=5000")
        return conn

    @contextmanager
    def transaction(self, immediate: bool = False) -> Iterator[sqlite3.Connection]:
        conn = self._connect()
        try:
            conn.execute("BEGIN IMMEDIATE" if immediate else "BEGIN")
            yield conn
            conn.execute("COMMIT")
        except Exception:
            try:
                conn.execute("ROLLBACK")
            except sqlite3.Error:
                pass
            raise
        finally:
            conn.close()

    @contextmanager
    def read_conn(self) -> Iterator[sqlite3.Connection]:
        conn = self._connect()
        try:
            yield conn
        finally:
            conn.close()

    def _ensure_schema(self) -> None:
        with self.read_conn() as conn:
            conn.executescript(
                """
                CREATE TABLE IF NOT EXISTS tasks (
                    id TEXT PRIMARY KEY,
                    dedupe_key TEXT NOT NULL,
                    source TEXT NOT NULL DEFAULT 'manual',
                    project_name TEXT NOT NULL,
                    repo_path TEXT NOT NULL,
                    title TEXT NOT NULL,
                    description TEXT NOT NULL DEFAULT '',
                    acceptance_criteria TEXT NOT NULL DEFAULT '',
                    test_command TEXT NOT NULL DEFAULT '',
                    assigned_agent TEXT NOT NULL DEFAULT 'auto',
                    reviewer_agent TEXT NOT NULL DEFAULT 'independent',
                    priority INTEGER NOT NULL DEFAULT 100,
                    status TEXT NOT NULL DEFAULT 'queued',
                    approved INTEGER NOT NULL DEFAULT 1,
                    approval_reason TEXT,
                    attempt_count INTEGER NOT NULL DEFAULT 0,
                    corrective_attempts INTEGER NOT NULL DEFAULT 0,
                    max_corrective_attempts INTEGER NOT NULL DEFAULT 2,
                    strategy_history_json TEXT NOT NULL DEFAULT '[]',
                    worktree_path TEXT,
                    branch_name TEXT,
                    base_commit TEXT,
                    verified_commit TEXT,
                    last_error TEXT,
                    next_corrective_action TEXT,
                    agent_conversation_id TEXT,
                    created_at TEXT NOT NULL,
                    updated_at TEXT NOT NULL
                );
                CREATE INDEX IF NOT EXISTS idx_tasks_status_prio ON tasks(status, priority ASC, created_at ASC);
                CREATE INDEX IF NOT EXISTS idx_tasks_dedupe ON tasks(dedupe_key, status);

                CREATE TABLE IF NOT EXISTS executions (
                    run_id TEXT PRIMARY KEY,
                    task_id TEXT NOT NULL,
                    attempt_no INTEGER NOT NULL,
                    agent TEXT NOT NULL,
                    strategy TEXT NOT NULL,
                    status TEXT NOT NULL,
                    worker_pid INTEGER,
                    heartbeat_at REAL NOT NULL,
                    started_at REAL NOT NULL,
                    finished_at REAL,
                    changed_files_json TEXT NOT NULL DEFAULT '[]',
                    diff_stat TEXT NOT NULL DEFAULT '',
                    test_exit_code INTEGER,
                    test_count INTEGER NOT NULL DEFAULT 0,
                    test_summary TEXT NOT NULL DEFAULT '',
                    test_output TEXT NOT NULL DEFAULT '',
                    commit_sha TEXT,
                    review_approved INTEGER NOT NULL DEFAULT 0,
                    review_notes TEXT NOT NULL DEFAULT '',
                    evidence_gate_passed INTEGER NOT NULL DEFAULT 0,
                    evidence_reasons_json TEXT NOT NULL DEFAULT '[]',
                    conversation_id TEXT,
                    trace_events_json TEXT NOT NULL DEFAULT '[]',
                    dispatch_context_json TEXT,
                    error TEXT,
                    FOREIGN KEY(task_id) REFERENCES tasks(id) ON DELETE CASCADE
                );
                CREATE INDEX IF NOT EXISTS idx_exec_task ON executions(task_id, started_at DESC);
                CREATE INDEX IF NOT EXISTS idx_exec_status ON executions(status, heartbeat_at);

                CREATE TABLE IF NOT EXISTS corrective_actions (
                    id TEXT PRIMARY KEY,
                    task_id TEXT NOT NULL,
                    source_run_id TEXT,
                    root_cause TEXT NOT NULL,
                    strategy TEXT NOT NULL,
                    status TEXT NOT NULL DEFAULT 'pending',
                    created_at TEXT NOT NULL,
                    resolved_at TEXT,
                    FOREIGN KEY(task_id) REFERENCES tasks(id) ON DELETE CASCADE
                );
                CREATE INDEX IF NOT EXISTS idx_corr_task_status ON corrective_actions(task_id, status);

                CREATE TABLE IF NOT EXISTS radar_items (
                    id TEXT PRIMARY KEY,
                    topic TEXT NOT NULL,
                    source_url TEXT NOT NULL DEFAULT '',
                    summary TEXT NOT NULL,
                    relevance TEXT NOT NULL DEFAULT 'medium',
                    recommended_action TEXT NOT NULL DEFAULT '',
                    linked_task_id TEXT,
                    status TEXT NOT NULL DEFAULT 'ingested',
                    created_at TEXT NOT NULL
                );
                CREATE INDEX IF NOT EXISTS idx_radar_created ON radar_items(created_at DESC);

                CREATE TABLE IF NOT EXISTS controller_state (
                    controller_id TEXT PRIMARY KEY,
                    pid INTEGER,
                    status TEXT NOT NULL,
                    heartbeat_at REAL NOT NULL,
                    last_watchdog_at REAL,
                    started_at REAL NOT NULL,
                    stopped_at REAL,
                    note TEXT NOT NULL DEFAULT ''
                );
                """
            )
        # Serialize schema inspection and ALTER across process starts.
        # executescript commits implicitly, so migrations need a separate transaction.
        with self.transaction(immediate=True) as conn:
            task_cols = {r["name"] for r in conn.execute("PRAGMA table_info(tasks)").fetchall()}
            if "agent_conversation_id" not in task_cols:
                conn.execute("ALTER TABLE tasks ADD COLUMN agent_conversation_id TEXT")
            exec_cols = {r["name"] for r in conn.execute("PRAGMA table_info(executions)").fetchall()}
            if "conversation_id" not in exec_cols:
                conn.execute("ALTER TABLE executions ADD COLUMN conversation_id TEXT")
            if "reviewer" not in exec_cols:
                conn.execute("ALTER TABLE executions ADD COLUMN reviewer TEXT")
            if "review_commit" not in exec_cols:
                conn.execute("ALTER TABLE executions ADD COLUMN review_commit TEXT")
            if "trace_events_json" not in exec_cols:
                conn.execute("ALTER TABLE executions ADD COLUMN trace_events_json TEXT NOT NULL DEFAULT '[]'")
            if "dispatch_context_json" not in exec_cols:
                conn.execute("ALTER TABLE executions ADD COLUMN dispatch_context_json TEXT")

    # --- Task Queue ---

    def _row_to_task(self, row: sqlite3.Row) -> dict[str, Any]:
        return {
            "id": row["id"],
            "dedupe_key": row["dedupe_key"],
            "source": row["source"],
            "project_name": row["project_name"],
            "repo_path": row["repo_path"],
            "title": row["title"],
            "description": row["description"],
            "acceptance_criteria": row["acceptance_criteria"],
            "test_command": row["test_command"],
            "assigned_agent": row["assigned_agent"],
            "reviewer_agent": row["reviewer_agent"],
            "priority": int(row["priority"]),
            "status": row["status"],
            "approved": bool(row["approved"]),
            "approval_reason": row["approval_reason"],
            "attempt_count": int(row["attempt_count"]),
            "corrective_attempts": int(row["corrective_attempts"]),
            "max_corrective_attempts": int(row["max_corrective_attempts"]),
            "strategy_history": json.loads(row["strategy_history_json"] or "[]"),
            "worktree_path": row["worktree_path"],
            "branch_name": row["branch_name"],
            "base_commit": row["base_commit"],
            "verified_commit": row["verified_commit"],
            "last_error": row["last_error"],
            "next_corrective_action": row["next_corrective_action"],
            "agent_conversation_id": row["agent_conversation_id"],
            "created_at": row["created_at"],
            "updated_at": row["updated_at"],
        }

    def enqueue_task(
        self,
        *,
        project_name: str,
        repo_path: str,
        title: str,
        description: str = "",
        acceptance_criteria: str = "",
        test_command: str = "",
        assigned_agent: str = "auto",
        reviewer_agent: str = "independent",
        source: str = "manual",
        priority: int = 100,
        max_corrective_attempts: int = 2,
        status: str = "queued",
        approved: bool = True,
        approval_reason: str | None = None,
        dedupe_key: str | None = None,
    ) -> tuple[dict[str, Any], bool]:
        """Atomically enqueue a task if no active duplicate exists. Returns (task, created)."""
        if (status, bool(approved)) not in {("queued", True), ("approval_required", False)}:
            raise TransitionConflict("Tasks must enter through the approved queue or approval-required state")
        if not 0 <= max_corrective_attempts <= 2:
            raise TransitionConflict("At most two corrective attempts are allowed")
        resolved_repo = str(Path(repo_path).expanduser().resolve())
        dkey = dedupe_key or compute_dedupe_key(project_name, resolved_repo, title, source=source)
        ts = now_iso()
        with self.transaction(immediate=True) as conn:
            existing = conn.execute(
                """
                SELECT * FROM tasks
                WHERE dedupe_key = ? AND status IN ('queued', 'approval_required', 'running')
                ORDER BY created_at DESC LIMIT 1
                """,
                (dkey,),
            ).fetchone()
            if existing is not None:
                return self._row_to_task(existing), False

            task_id = f"tsk_{uuid.uuid4().hex[:10]}"
            conn.execute(
                """
                INSERT INTO tasks (
                    id, dedupe_key, source, project_name, repo_path, title, description,
                    acceptance_criteria, test_command, assigned_agent, reviewer_agent,
                    priority, status, approved, approval_reason,
                    attempt_count, corrective_attempts, max_corrective_attempts,
                    strategy_history_json, created_at, updated_at
                ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, 0, 0, ?, '[]', ?, ?)
                """,
                (
                    task_id,
                    dkey,
                    source,
                    project_name,
                    resolved_repo,
                    title[:300],
                    description[:4000],
                    acceptance_criteria[:2000],
                    test_command[:500],
                    assigned_agent,
                    reviewer_agent,
                    int(priority),
                    status,
                    1 if approved else 0,
                    approval_reason,
                    int(max_corrective_attempts),
                    ts,
                    ts,
                ),
            )
            row = conn.execute("SELECT * FROM tasks WHERE id = ?", (task_id,)).fetchone()
            return self._row_to_task(row), True

    def get_task(self, task_id: str) -> dict[str, Any] | None:
        with self.read_conn() as conn:
            row = conn.execute("SELECT * FROM tasks WHERE id = ?", (task_id,)).fetchone()
            return self._row_to_task(row) if row else None

    def list_tasks(self, status: str | None = None, limit: int = 100) -> list[dict[str, Any]]:
        with self.read_conn() as conn:
            if status:
                rows = conn.execute(
                    "SELECT * FROM tasks WHERE status = ? ORDER BY priority ASC, created_at ASC LIMIT ?",
                    (status, max(1, min(limit, 500))),
                ).fetchall()
            else:
                rows = conn.execute(
                    "SELECT * FROM tasks ORDER BY priority ASC, created_at DESC LIMIT ?",
                    (max(1, min(limit, 500)),),
                ).fetchall()
            return [self._row_to_task(r) for r in rows]

    def claim_next_queued_task(self, *, task_id: str | None = None) -> dict[str, Any] | None:
        """Atomically claim one eligible queued task and transition it to 'running', preventing concurrent duplicates."""
        ts = now_iso()
        with self.transaction(immediate=True) as conn:
            if task_id:
                row = conn.execute(
                    "SELECT * FROM tasks WHERE id = ? AND status = 'queued' AND approved = 1",
                    (task_id,),
                ).fetchone()
            else:
                row = conn.execute(
                    """
                    SELECT t.* FROM tasks t
                    WHERE t.status = 'queued' AND t.approved = 1
                      AND NOT EXISTS (
                          SELECT 1 FROM tasks r
                          WHERE r.status = 'running' AND r.dedupe_key = t.dedupe_key
                      )
                    ORDER BY t.priority ASC, t.created_at ASC
                    LIMIT 1
                    """
                ).fetchone()
            if row is None:
                return None

            # Double-check no concurrent running task with the same dedupe_key
            dup = conn.execute(
                "SELECT 1 FROM tasks WHERE status = 'running' AND dedupe_key = ?",
                (row["dedupe_key"],),
            ).fetchone()
            if dup is not None:
                return None

            new_attempts = int(row["attempt_count"]) + 1
            conn.execute(
                "UPDATE tasks SET status = 'running', attempt_count = ?, updated_at = ? WHERE id = ?",
                (new_attempts, ts, row["id"]),
            )
            updated = conn.execute("SELECT * FROM tasks WHERE id = ?", (row["id"],)).fetchone()
            return self._row_to_task(updated)

    def update_task(self, task_id: str, *, expected_attempt: int, **fields: Any) -> dict[str, Any]:
        """Metadata/authorization denial only; terminal states have dedicated transactions."""
        allowed = {
            "approval_reason",
            "strategy_history",
            "worktree_path",
            "branch_name",
            "base_commit",
            "last_error",
            "next_corrective_action",
            "agent_conversation_id",
        }
        denial = fields.get("status") == "approval_required" and fields.get("approved") is False
        if denial:
            allowed |= {"status", "approved"}
        if set(fields) - allowed:
            raise TransitionConflict("Use a governed transition instead of changing task state directly")
        cols: list[str] = ["updated_at = ?"]
        vals: list[Any] = [now_iso()]
        for key, val in fields.items():
            if key == "strategy_history":
                cols.append("strategy_history_json = ?")
                vals.append(json.dumps(val))
            elif key == "approved":
                cols.append("approved = ?")
                vals.append(1 if val else 0)
            else:
                cols.append(f"{key} = ?")
                vals.append(val)
        with self.transaction(immediate=True) as conn:
            row = conn.execute("SELECT * FROM tasks WHERE id = ?", (task_id,)).fetchone()
            require_attempt(row, expected_attempt)
            if denial and conn.execute("SELECT 1 FROM executions WHERE task_id = ? AND status = 'running'", (task_id,)).fetchone():
                raise TransitionConflict("Cannot deny an already dispatched attempt")
            conn.execute(f"UPDATE tasks SET {', '.join(cols)} WHERE id = ?", [*vals, task_id])
            updated = conn.execute("SELECT * FROM tasks WHERE id = ?", (task_id,)).fetchone()
            return self._row_to_task(updated)

    def recover_attempt(
        self,
        task_id: str,
        *,
        expected_attempt: int,
        run_id: str | None,
        reason: str,
        strategy: str,
        history: list[str] | None = None,
    ) -> dict[str, Any]:
        """Persist the corrective action and bounded retry together, or escalate."""
        with self.transaction(immediate=True) as conn:
            row = conn.execute("SELECT * FROM tasks WHERE id = ?", (task_id,)).fetchone()
            require_attempt(row, expected_attempt)
            runs = conn.execute(
                "SELECT * FROM executions WHERE task_id = ? AND attempt_no = ?",
                (task_id, expected_attempt),
            ).fetchall()
            if runs and (len(runs) != 1 or runs[0]["run_id"] != run_id or runs[0]["status"] not in {"failed", "stalled", "interrupted"}):
                raise TransitionConflict("Recovery requires a failed current run, not an active or verified one")
            if not runs and run_id is not None:
                raise TransitionConflict("Recovery run does not belong to this attempt")
            used, maximum = int(row["corrective_attempts"]), int(row["max_corrective_attempts"])
            retry = used < min(maximum, 2)
            status = "queued" if retry else "escalated"
            if retry:
                conn.execute(
                    """
                    INSERT INTO corrective_actions
                        (id, task_id, source_run_id, root_cause, strategy, status, created_at)
                    VALUES (?, ?, ?, ?, ?, 'pending', ?)
                    """,
                    (f"corr_{uuid.uuid4().hex[:10]}", task_id, run_id, reason[:1000], strategy[:200], now_iso()),
                )
            next_action = (
                f"Corrective attempt {used + 1}/{maximum} ({strategy}): {reason[:180]}"
                if retry
                else f"Escalated after {used} distinct corrective attempts: {reason[:180]}"
            )
            conn.execute(
                """
                UPDATE tasks
                SET status = ?, corrective_attempts = ?, last_error = ?,
                    next_corrective_action = ?, strategy_history_json = ?, updated_at = ?
                WHERE id = ?
                """,
                (
                    status,
                    used + int(retry),
                    reason,
                    next_action,
                    json.dumps(history) if history is not None else row["strategy_history_json"],
                    now_iso(),
                    task_id,
                ),
            )
            return self._row_to_task(conn.execute("SELECT * FROM tasks WHERE id = ?", (task_id,)).fetchone())

    # --- Executions & Heartbeat ---

    def _row_to_execution(self, row: sqlite3.Row) -> dict[str, Any]:
        return {
            "run_id": row["run_id"],
            "task_id": row["task_id"],
            "attempt_no": int(row["attempt_no"]),
            "agent": row["agent"],
            "strategy": row["strategy"],
            "status": row["status"],
            "worker_pid": row["worker_pid"],
            "heartbeat_at": float(row["heartbeat_at"]),
            "started_at": float(row["started_at"]),
            "finished_at": float(row["finished_at"]) if row["finished_at"] is not None else None,
            "changed_files": json.loads(row["changed_files_json"] or "[]"),
            "diff_stat": row["diff_stat"],
            "test_exit_code": row["test_exit_code"],
            "test_count": int(row["test_count"]),
            "test_summary": row["test_summary"],
            "test_output": row["test_output"],
            "commit_sha": row["commit_sha"],
            "review_approved": bool(row["review_approved"]),
            "review_notes": row["review_notes"],
            "reviewer": row["reviewer"],
            "review_commit": row["review_commit"],
            "evidence_gate_passed": bool(row["evidence_gate_passed"]),
            "evidence_reasons": json.loads(row["evidence_reasons_json"] or "[]"),
            "conversation_id": row["conversation_id"],
            "trace_events": json.loads(row["trace_events_json"] or "[]"),
            "dispatch_context": json.loads(row["dispatch_context_json"]) if row["dispatch_context_json"] else None,
            "error": row["error"],
        }

    def create_execution(
        self,
        *,
        task_id: str,
        attempt_no: int,
        agent: str,
        strategy: str,
        worker_pid: int | None = None,
        now_ts: float | None = None,
    ) -> dict[str, Any]:
        ts = float(now_ts if now_ts is not None else time.time())
        run_id = f"run_{uuid.uuid4().hex[:12]}"
        with self.transaction(immediate=True) as conn:
            task = conn.execute("SELECT * FROM tasks WHERE id = ?", (task_id,)).fetchone()
            require_attempt(task, attempt_no)
            if conn.execute(
                "SELECT 1 FROM executions WHERE task_id = ? AND (attempt_no = ? OR status = 'running')",
                (task_id, attempt_no),
            ).fetchone():
                raise TransitionConflict("Duplicate dispatch for a claimed attempt")
            conn.execute(
                """
                INSERT INTO executions (
                    run_id, task_id, attempt_no, agent, strategy, status,
                    worker_pid, heartbeat_at, started_at
                ) VALUES (?, ?, ?, ?, ?, 'running', ?, ?, ?)
                """,
                (run_id, task_id, attempt_no, agent, strategy, worker_pid, ts, ts),
            )
            row = conn.execute("SELECT * FROM executions WHERE run_id = ?", (run_id,)).fetchone()
            return self._row_to_execution(row)

    def record_dispatch_context(self, run_id: str, context: dict[str, Any]) -> None:
        """Persist the declared configuration once, before invoking the worker."""
        payload = json.dumps(context, sort_keys=True, separators=(",", ":"), allow_nan=False)
        with self.transaction(immediate=True) as conn:
            run = conn.execute("SELECT * FROM executions WHERE run_id = ?", (run_id,)).fetchone()
            if run is None or run["status"] != "running":
                raise TransitionConflict("Execution is no longer active")
            task = conn.execute("SELECT * FROM tasks WHERE id = ?", (run["task_id"],)).fetchone()
            require_attempt(task, run["attempt_no"])
            if run["dispatch_context_json"] is not None:
                raise TransitionConflict("Dispatch context is already recorded")
            validate_dispatch_context(context, agent=run["agent"], strategy=run["strategy"],
                                      reviewer=task["reviewer_agent"], base_commit=task["base_commit"],
                                      test_command=task["test_command"])
            conn.execute("UPDATE executions SET dispatch_context_json = ? WHERE run_id = ?", (payload, run_id))

    def get_execution(self, run_id: str) -> dict[str, Any] | None:
        with self.read_conn() as conn:
            row = conn.execute("SELECT * FROM executions WHERE run_id = ?", (run_id,)).fetchone()
            return self._row_to_execution(row) if row is not None else None

    def touch_execution_heartbeat(self, run_id: str, *, worker_pid: int | None = None, now_ts: float | None = None) -> None:
        """Say that the run is alive. Without a worker_pid, no agent process is running at the moment."""
        ts = float(now_ts if now_ts is not None else time.time())
        with self.transaction(immediate=True) as conn:
            conn.execute(
                """
                UPDATE executions
                SET heartbeat_at = ?, worker_pid = ?
                WHERE run_id = ? AND status = 'running'
                  AND EXISTS (
                      SELECT 1 FROM tasks t
                      WHERE t.id = executions.task_id
                        AND t.status = 'running'
                        AND t.approved = 1
                        AND t.attempt_count = executions.attempt_no
                  )
                """,
                (ts, worker_pid, run_id),
            )

    def finish_execution(
        self,
        run_id: str,
        *,
        status: str,
        changed_files: list[str] | None = None,
        diff_stat: str = "",
        test_exit_code: int | None = None,
        test_count: int = 0,
        test_summary: str = "",
        test_output: str = "",
        commit_sha: str | None = None,
        review_approved: bool = False,
        review_notes: str = "",
        reviewer: str | None = None,
        review_commit: str | None = None,
        expected_heartbeat: float | None = None,
        evidence_gate_passed: bool = False,
        evidence_reasons: list[str] | None = None,
        conversation_id: str | None = None,
        trace_events: list[dict[str, Any]] | None = None,
        error: str | None = None,
        environment_blocked: bool = False,
        now_ts: float | None = None,
    ) -> dict[str, Any]:
        ts = float(now_ts if now_ts is not None else time.time())
        bounded_events = (trace_events or [])[:120]
        with self.transaction(immediate=True) as conn:
            if status not in {"verified", "failed", "stalled", "interrupted"}:
                raise TransitionConflict("Invalid terminal execution state")
            run = conn.execute("SELECT * FROM executions WHERE run_id = ?", (run_id,)).fetchone()
            if run is None or run["status"] != "running":
                raise TransitionConflict("Execution is no longer active")
            if expected_heartbeat is not None and run["heartbeat_at"] != expected_heartbeat:
                raise TransitionConflict("Execution heartbeat changed during recovery")
            task = conn.execute("SELECT * FROM tasks WHERE id = ?", (run["task_id"],)).fetchone()
            require_attempt(task, run["attempt_no"])
            if status == "verified":
                require_verified_evidence(
                    commit_sha=commit_sha,
                    review_commit=review_commit,
                    worker=run["agent"],
                    reviewer=reviewer,
                    changed_files=changed_files,
                    test_exit_code=test_exit_code,
                    test_count=test_count,
                    review_approved=review_approved,
                    evidence_gate_passed=evidence_gate_passed,
                    evidence_reasons=evidence_reasons,
                    error=error,
                )
            elif evidence_gate_passed:
                raise TransitionConflict("A failed or interrupted run cannot pass the evidence gate")
            if environment_blocked and (status != "interrupted" or test_count != 0 or test_exit_code != 127):
                raise TransitionConflict("Environmental pause requires an interrupted, unexecuted test")
            conn.execute(
                """
                UPDATE executions
                SET status = ?, finished_at = ?, heartbeat_at = ?,
                    changed_files_json = ?, diff_stat = ?,
                    test_exit_code = ?, test_count = ?, test_summary = ?, test_output = ?,
                    commit_sha = ?, review_approved = ?, review_notes = ?,
                    reviewer = ?, review_commit = ?,
                    evidence_gate_passed = ?, evidence_reasons_json = ?,
                    conversation_id = ?, trace_events_json = ?, error = ?
                WHERE run_id = ?
                """,
                (
                    status,
                    ts,
                    ts,
                    json.dumps(changed_files or []),
                    diff_stat[:2000],
                    test_exit_code,
                    int(test_count),
                    test_summary[:400],
                    test_output[:8000],
                    commit_sha,
                    1 if review_approved else 0,
                    review_notes[:1000],
                    reviewer,
                    review_commit,
                    1 if evidence_gate_passed else 0,
                    json.dumps(evidence_reasons or []),
                    conversation_id,
                    json.dumps(bounded_events),
                    error[:1000] if error else None,
                    run_id,
                ),
            )
            if status == "verified":
                conn.execute(
                    """
                    UPDATE tasks
                    SET status = 'verified', verified_commit = ?, last_error = NULL,
                        next_corrective_action = NULL, agent_conversation_id = ?, updated_at = ?
                    WHERE id = ?
                    """,
                    (commit_sha, conversation_id, now_iso(), task["id"]),
                )
            if environment_blocked:
                history = json.loads(task["strategy_history_json"] or "[]")
                if history and history[-1] == run["strategy"]:
                    history.pop()
                conn.execute(
                    """UPDATE tasks SET status = 'queued', last_error = ?,
                       strategy_history_json = ?, agent_conversation_id = NULL, updated_at = ?
                       WHERE id = ?""",
                    (error, json.dumps(history), now_iso(), task["id"]),
                )
            row = conn.execute("SELECT * FROM executions WHERE run_id = ?", (run_id,)).fetchone()
            return self._row_to_execution(row)

    def list_executions(self, *, task_id: str | None = None, status: str | None = None, limit: int = 50) -> list[dict[str, Any]]:
        clauses: list[str] = []
        params: list[Any] = []
        if task_id:
            clauses.append("task_id = ?")
            params.append(task_id)
        if status:
            clauses.append("status = ?")
            params.append(status)
        where = f"WHERE {' AND '.join(clauses)}" if clauses else ""
        params.append(max(1, min(limit, 500)))
        with self.read_conn() as conn:
            rows = conn.execute(
                f"SELECT * FROM executions {where} ORDER BY started_at DESC LIMIT ?",
                params,
            ).fetchall()
            return [self._row_to_execution(r) for r in rows]

    # --- Mandatory Corrective Actions ---

    def add_corrective_action(
        self,
        *,
        task_id: str,
        source_run_id: str | None,
        root_cause: str,
        strategy: str,
    ) -> dict[str, Any]:
        cid = f"corr_{uuid.uuid4().hex[:10]}"
        ts = now_iso()
        with self.transaction(immediate=True) as conn:
            conn.execute(
                """
                INSERT INTO corrective_actions (id, task_id, source_run_id, root_cause, strategy, status, created_at)
                VALUES (?, ?, ?, ?, ?, 'pending', ?)
                """,
                (cid, task_id, source_run_id, root_cause[:1000], strategy[:200], ts),
            )
            row = conn.execute("SELECT * FROM corrective_actions WHERE id = ?", (cid,)).fetchone()
            return dict(row)

    def list_corrective_actions(self, *, task_id: str | None = None, status: str | None = None) -> list[dict[str, Any]]:
        clauses: list[str] = []
        params: list[Any] = []
        if task_id:
            clauses.append("task_id = ?")
            params.append(task_id)
        if status:
            clauses.append("status = ?")
            params.append(status)
        where = f"WHERE {' AND '.join(clauses)}" if clauses else ""
        with self.read_conn() as conn:
            rows = conn.execute(
                f"SELECT * FROM corrective_actions {where} ORDER BY created_at ASC",
                params,
            ).fetchall()
            return [dict(r) for r in rows]

    def mark_corrective_actions(self, task_id: str, new_status: str, *, expected_attempt: int) -> int:
        ts = now_iso()
        with self.transaction(immediate=True) as conn:
            require_attempt(conn.execute("SELECT * FROM tasks WHERE id = ?", (task_id,)).fetchone(), expected_attempt)
            cur = conn.execute(
                "UPDATE corrective_actions SET status = ?, resolved_at = ? WHERE task_id = ? AND status = 'pending'",
                (new_status, ts, task_id),
            )
            return int(cur.rowcount or 0)

    # --- Technology Intelligence Radar ---

    def add_radar_item(
        self,
        *,
        topic: str,
        summary: str,
        source_url: str = "",
        relevance: str = "medium",
        recommended_action: str = "",
        linked_task_id: str | None = None,
    ) -> dict[str, Any]:
        rid = f"rad_{uuid.uuid4().hex[:10]}"
        ts = now_iso()
        with self.transaction(immediate=True) as conn:
            conn.execute(
                """
                INSERT INTO radar_items (id, topic, source_url, summary, relevance, recommended_action, linked_task_id, status, created_at)
                VALUES (?, ?, ?, ?, ?, ?, ?, 'ingested', ?)
                """,
                (rid, topic[:240], source_url[:500], summary[:2000], relevance[:20], recommended_action[:500], linked_task_id, ts),
            )
            row = conn.execute("SELECT * FROM radar_items WHERE id = ?", (rid,)).fetchone()
            return dict(row)

    def list_radar_items(self, limit: int = 50) -> list[dict[str, Any]]:
        with self.read_conn() as conn:
            rows = conn.execute("SELECT * FROM radar_items ORDER BY created_at DESC LIMIT ?", (max(1, min(limit, 200)),)).fetchall()
            return [dict(r) for r in rows]

    # --- Controller Heartbeat & Lifecycle ---

    def record_controller_heartbeat(
        self,
        *,
        controller_id: str = "primary",
        status: str = "running",
        pid: int | None = None,
        note: str = "",
        last_watchdog_at: float | None = None,
        now_ts: float | None = None,
    ) -> dict[str, Any]:
        ts = float(now_ts if now_ts is not None else time.time())
        proc_pid = os.getpid() if pid is None else pid
        with self.transaction(immediate=True) as conn:
            existing = conn.execute("SELECT * FROM controller_state WHERE controller_id = ?", (controller_id,)).fetchone()
            started = float(existing["started_at"]) if existing and status == "running" and existing["status"] == "running" else ts
            stopped = ts if status == "stopped" else None
            wd = last_watchdog_at if last_watchdog_at is not None else (float(existing["last_watchdog_at"]) if existing and existing["last_watchdog_at"] is not None else None)
            conn.execute(
                """
                INSERT OR REPLACE INTO controller_state (
                    controller_id, pid, status, heartbeat_at, last_watchdog_at, started_at, stopped_at, note
                ) VALUES (?, ?, ?, ?, ?, ?, ?, ?)
                """,
                (controller_id, proc_pid, status, ts, wd, started, stopped, note[:400]),
            )
            row = conn.execute("SELECT * FROM controller_state WHERE controller_id = ?", (controller_id,)).fetchone()
            return dict(row)

    def get_controller_state(self, controller_id: str = "primary") -> dict[str, Any] | None:
        with self.read_conn() as conn:
            row = conn.execute("SELECT * FROM controller_state WHERE controller_id = ?", (controller_id,)).fetchone()
            return dict(row) if row else None

    def summary_counts(self) -> dict[str, Any]:
        with self.read_conn() as conn:
            rows = conn.execute("SELECT status, COUNT(*) AS cnt FROM tasks GROUP BY status").fetchall()
            by_status = {r["status"]: int(r["cnt"]) for r in rows}
            total_execs = int(conn.execute("SELECT COUNT(*) FROM executions").fetchone()[0])
            verified_execs = int(conn.execute("SELECT COUNT(*) FROM executions WHERE evidence_gate_passed = 1").fetchone()[0])
            pending_corr = int(conn.execute("SELECT COUNT(*) FROM corrective_actions WHERE status = 'pending'").fetchone()[0])
            radar_cnt = int(conn.execute("SELECT COUNT(*) FROM radar_items").fetchone()[0])
            return {
                "tasks_by_status": by_status,
                "tasks_total": sum(by_status.values()),
                "executions_total": total_execs,
                "executions_verified": verified_execs,
                "pending_corrective_actions": pending_corr,
                "radar_items": radar_cnt,
            }
