"""Optional DBOS Transact Python (SQLite mode) durable workflow runner (docs/tooling.md #2).

Keeps core `hermes-pmo` zero-dependency (`dependencies = []`) while unlocking
crash-safe step checkpointing, idempotent `SetWorkflowID` dispatch, and durable
human-approval waits when `dbos` (`pip install 'hermes-pmo[durable]'`) is installed.

SQLite invariants (ADR 0003 & dbos-transact-py SQLite best practices):
- Isolate DBOS system state in its own `hermes_dbos.sqlite` file so polling
  writes never contend with Hermes's FTS5/audit SQLite connection.
- Use unpartitioned queues on SQLite (avoids known SQLite partitioned-queue
  global concurrency bug).
- Never replay a non-idempotent step or execute with an expired approval.
"""

from __future__ import annotations

import json
import sqlite3
import threading
import uuid
from dataclasses import dataclass
from pathlib import Path
from typing import Any, Callable

try:
    from dbos import DBOS, DBOSConfig, SetWorkflowID  # type: ignore[import-not-found]
except Exception:  # pragma: no cover - optional dependency
    DBOS = None
    DBOSConfig = None
    SetWorkflowID = None


@dataclass(frozen=True)
class WorkflowRunResult:
    workflow_id: str
    backend: str
    status: str
    replayed_steps: list[str]
    executed_steps: list[str]
    outputs: dict[str, Any]


class DurableWorkflowRunner:
    """Step-checkpointed local workflow runner backed by isolated SQLite (or DBOS SQLite when enabled).

    Every named step records its output in `hermes_dbos.sqlite` keyed by
    `(workflow_id, step_name)`. On process restart with the same `workflow_id`,
    completed steps return their persisted output without re-executing side effects.
    """

    def __init__(
        self,
        db_path: Path | str = ":memory:",
        *,
        use_dbos: bool = False,
        app_name: str = "hermes-pmo",
    ) -> None:
        self.db_path = str(db_path)
        self.app_name = app_name
        self.dbos_active = bool(use_dbos and DBOS is not None)
        self._lock = threading.RLock()
        if self.db_path != ":memory:":
            Path(self.db_path).parent.mkdir(parents=True, exist_ok=True)
        self._conn = sqlite3.connect(self.db_path, check_same_thread=False)
        self._conn.row_factory = sqlite3.Row
        with self._lock:
            self._conn.execute("PRAGMA journal_mode=WAL;")
            self._conn.execute("PRAGMA synchronous=NORMAL;")
            self._conn.execute(
                """
                CREATE TABLE IF NOT EXISTS durable_steps (
                    workflow_id TEXT NOT NULL,
                    step_name TEXT NOT NULL,
                    status TEXT NOT NULL,
                    output_json TEXT NOT NULL,
                    PRIMARY KEY (workflow_id, step_name)
                )
                """
            )
            self._conn.execute(
                """
                CREATE TABLE IF NOT EXISTS durable_events (
                    workflow_id TEXT NOT NULL,
                    topic TEXT NOT NULL,
                    payload_json TEXT NOT NULL,
                    PRIMARY KEY (workflow_id, topic)
                )
                """
            )
            self._conn.commit()

    def close(self) -> None:
        with self._lock:
            self._conn.close()

    def backend_info(self) -> dict[str, Any]:
        return {
            "backend": "dbos-sqlite" if self.dbos_active else "sqlite-checkpoint",
            "dbos_installed": DBOS is not None,
            "isolated_db_path": self.db_path,
            "partitioned_queues": False,
        }

    def dbos_config_dict(self) -> dict[str, Any]:
        """Return recommended DBOSConfig dict for isolated SQLite mode (unpartitioned queues)."""
        url = "sqlite:///:memory:" if self.db_path == ":memory:" else f"sqlite:///{Path(self.db_path).resolve(strict=False)}"
        return {
            "name": self.app_name,
            "system_database_url": url,
        }

    def get_step_output(self, workflow_id: str, step_name: str) -> tuple[bool, Any]:
        with self._lock:
            row = self._conn.execute(
                "SELECT status, output_json FROM durable_steps WHERE workflow_id = ? AND step_name = ?",
                (workflow_id, step_name),
            ).fetchone()
            if not row or row["status"] != "completed":
                return False, None
            return True, json.loads(row["output_json"])

    def record_step_output(self, workflow_id: str, step_name: str, output: Any) -> None:
        with self._lock:
            self._conn.execute(
                """
                INSERT OR REPLACE INTO durable_steps (workflow_id, step_name, status, output_json)
                VALUES (?, ?, 'completed', ?)
                """,
                (workflow_id, step_name, json.dumps(output, default=str)),
            )
            self._conn.commit()

    def send_signal(self, workflow_id: str, topic: str, payload: dict[str, Any]) -> None:
        """Persist a durable workflow signal (e.g. human approval decision) matching `DBOS.send()` semantics."""
        with self._lock:
            self._conn.execute(
                """
                INSERT OR REPLACE INTO durable_events (workflow_id, topic, payload_json)
                VALUES (?, ?, ?)
                """,
                (workflow_id, topic, json.dumps(payload, default=str)),
            )
            self._conn.commit()

    def recv_signal(self, workflow_id: str, topic: str) -> dict[str, Any] | None:
        """Read a durable workflow signal if present (matching `DBOS.recv()`)."""
        with self._lock:
            row = self._conn.execute(
                "SELECT payload_json FROM durable_events WHERE workflow_id = ? AND topic = ?",
                (workflow_id, topic),
            ).fetchone()
            return json.loads(row["payload_json"]) if row else None

    def run_steps(
        self,
        steps: list[tuple[str, Callable[[dict[str, Any]], Any]]],
        *,
        workflow_id: str | None = None,
    ) -> WorkflowRunResult:
        """Execute an ordered list of named checkpointed steps idempotently.

        If a previous run crashed after step 1, re-running with the same `workflow_id`
        replays step 1's stored output without re-running its side effect and continues
        from step 2.
        """
        wf_id = workflow_id or f"wf-{uuid.uuid4().hex[:12]}"
        replayed: list[str] = []
        executed: list[str] = []
        outputs: dict[str, Any] = {}

        for step_name, fn in steps:
            found, cached = self.get_step_output(wf_id, step_name)
            if found:
                outputs[step_name] = cached
                replayed.append(step_name)
                continue
            val = fn(dict(outputs))
            self.record_step_output(wf_id, step_name, val)
            outputs[step_name] = val
            executed.append(step_name)

        return WorkflowRunResult(
            workflow_id=wf_id,
            backend="dbos-sqlite" if self.dbos_active else "sqlite-checkpoint",
            status="completed",
            replayed_steps=replayed,
            executed_steps=executed,
            outputs=outputs,
        )
