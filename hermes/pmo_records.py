"""Durable assignment, run and outbox records, kept in the existing Hermes database.

The database, not the code path, enforces the rules that matter: one row per task, one active task per project, and
one queued copy of each write to the system of record.
"""

from __future__ import annotations

import datetime as dt
import json
import sqlite3
import uuid
from typing import Any, Callable

from hermes.redaction import redact_structure, redact_text
from hermes.storage import HermesStore, canonical_json
from hermes.tracker import TrackerError, TrackerRejected

ACTIVE = ("claiming", "running")
SCHEMA = """
CREATE TABLE IF NOT EXISTS pmo_assignments (
    task_id TEXT PRIMARY KEY, project TEXT NOT NULL, workstream_id TEXT NOT NULL, title TEXT NOT NULL,
    contract_hash TEXT NOT NULL, state TEXT NOT NULL, agent TEXT DEFAULT '', reviewer TEXT DEFAULT '',
    run_id TEXT DEFAULT '', paths_json TEXT DEFAULT '[]', worktree_id TEXT DEFAULT '', job_id TEXT DEFAULT '',
    blocker TEXT DEFAULT '', next_action TEXT DEFAULT '', evidence_json TEXT DEFAULT '{}',
    cancel_requested INTEGER NOT NULL DEFAULT 0, round INTEGER NOT NULL DEFAULT 1,
    created_at TEXT NOT NULL, updated_at TEXT NOT NULL
);
CREATE UNIQUE INDEX IF NOT EXISTS pmo_one_active_per_project ON pmo_assignments(project)
    WHERE state IN ('claiming','running');
CREATE TABLE IF NOT EXISTS pmo_runs (
    run_id TEXT PRIMARY KEY, task_id TEXT NOT NULL, contract_hash TEXT NOT NULL, round INTEGER NOT NULL,
    attempt INTEGER NOT NULL, state TEXT NOT NULL, agent TEXT NOT NULL, reviewer TEXT NOT NULL,
    base_sha TEXT DEFAULT '', commit_sha TEXT DEFAULT '', tree_sha TEXT DEFAULT '',
    failure_kind TEXT DEFAULT '', cause TEXT DEFAULT '', next_action TEXT DEFAULT '',
    result_json TEXT DEFAULT '{}', started_at TEXT NOT NULL, ended_at TEXT DEFAULT '',
    UNIQUE(task_id, contract_hash, round, attempt)
);
CREATE TABLE IF NOT EXISTS pmo_standing (
    task_id TEXT NOT NULL, contract_hash TEXT NOT NULL, project TEXT NOT NULL, day TEXT NOT NULL,
    outcome TEXT NOT NULL DEFAULT '', started_at TEXT NOT NULL, PRIMARY KEY(task_id, contract_hash)
);
CREATE TABLE IF NOT EXISTS tracker_outbox (
    seq INTEGER PRIMARY KEY AUTOINCREMENT, event_key TEXT NOT NULL UNIQUE, task_id TEXT NOT NULL, op TEXT NOT NULL,
    payload_json TEXT NOT NULL, status TEXT NOT NULL DEFAULT 'pending', tries INTEGER NOT NULL DEFAULT 0,
    next_at TEXT NOT NULL, last_error TEXT DEFAULT '', created_at TEXT NOT NULL, saved_at TEXT DEFAULT ''
);
CREATE TABLE IF NOT EXISTS pmo_cache (key TEXT PRIMARY KEY, value_json TEXT NOT NULL, saved_at TEXT NOT NULL);
"""


def iso(now: dt.datetime) -> str:
    return now.astimezone(dt.timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")


class PmoRecords:
    def __init__(self, store: HermesStore, clock: Callable[[], dt.datetime]) -> None:
        self.store, self.clock = store, clock
        with store._lock:
            store._conn.executescript(SCHEMA)
            store._conn.commit()

    def _run(self, sql: str, args: tuple[Any, ...] = ()) -> int:
        with self.store._lock:
            try:
                count = self.store._conn.execute(sql, args).rowcount
                self.store._conn.commit()
                return count
            except sqlite3.Error:
                self.store._conn.rollback()
                raise

    def _rows(self, sql: str, args: tuple[Any, ...] = ()) -> list[dict[str, Any]]:
        with self.store._lock:
            rows = [dict(r) for r in self.store._conn.execute(sql, args).fetchall()]
        for row in rows:
            for key in [k for k in row if k.endswith("_json")]:
                row[key[:-5]] = json.loads(row.pop(key) or "null")
        return rows

    # ---- assignments ----

    def assignment(self, task_id: str) -> dict[str, Any] | None:
        return next(iter(self._rows("SELECT * FROM pmo_assignments WHERE task_id=?", (task_id,))), None)

    def assignments(self, project: str | None = None) -> list[dict[str, Any]]:
        where, args = (" WHERE project=?", (project,)) if project else ("", ())
        return self._rows(f"SELECT * FROM pmo_assignments{where} ORDER BY updated_at DESC", args)

    def claim(self, *, task_id: str, project: str, workstream_id: str, title: str, contract_hash: str, paths: list[str]) -> bool:
        """Take the project's single slot for this task. False when the task or the slot is already taken."""
        now = iso(self.clock())
        try:
            return self._run(
                """INSERT INTO pmo_assignments(task_id,project,workstream_id,title,contract_hash,state,paths_json,created_at,updated_at)
                   VALUES(?,?,?,?,?,'claiming',?,?,?)
                   ON CONFLICT(task_id) DO UPDATE SET state='claiming', title=excluded.title,
                     paths_json=excluded.paths_json, blocker='', next_action='', cancel_requested=0, agent='', reviewer='',
                     run_id='', worktree_id='', evidence_json='{}', updated_at=excluded.updated_at,
                     round=CASE WHEN contract_hash=excluded.contract_hash THEN round ELSE round+1 END,
                     contract_hash=excluded.contract_hash
                   WHERE state='ready' OR (contract_hash<>excluded.contract_hash AND state NOT IN ('claiming','running'))""",
                (task_id, project, workstream_id, title, contract_hash, canonical_json(paths), now, now),
            ) == 1
        except sqlite3.IntegrityError:
            return False

    def update(self, task_id: str, **fields: Any) -> dict[str, Any]:
        values = {
            (f"{k}_json" if k in ("evidence", "paths") else k): canonical_json(redact_structure(v)) if k in ("evidence", "paths") else v
            for k, v in fields.items()
        }
        values["updated_at"] = iso(self.clock())
        self._run(f"UPDATE pmo_assignments SET {','.join(f'{k}=?' for k in values)} WHERE task_id=?", (*values.values(), task_id))
        return self.assignment(task_id) or {}

    # ---- work started under standing approval ----

    def standing_start(self, *, task_id: str, contract_hash: str, project: str, day: str) -> None:
        self._run("INSERT OR IGNORE INTO pmo_standing(task_id,contract_hash,project,day,started_at) VALUES(?,?,?,?,?)",
                  (task_id, contract_hash, project, day, iso(self.clock())))

    def standing(self, project: str) -> list[dict[str, Any]]:
        return self._rows("SELECT * FROM pmo_standing WHERE project=? ORDER BY rowid", (project,))

    def standing_outcome(self, a: dict[str, Any], outcome: str) -> None:
        self._run("UPDATE pmo_standing SET outcome=? WHERE task_id=? AND contract_hash=?", (outcome, a["task_id"], a["contract_hash"]))

    def standing_resume(self, project: str) -> int:
        return self._run("UPDATE pmo_standing SET outcome='cleared' WHERE project=? AND outcome='escalated'", (project,))

    # ---- runs ----

    def start_run(self, a: dict[str, Any], *, agent: str, reviewer: str, base_sha: str) -> dict[str, Any]:
        run_id = f"run-{uuid.uuid4().hex[:12]}"
        with self.store._lock:
            n = len(self.runs(a["task_id"], a["contract_hash"], a["round"])) + 1
            self._run(
                "INSERT INTO pmo_runs(run_id,task_id,contract_hash,round,attempt,state,agent,reviewer,base_sha,started_at) VALUES(?,?,?,?,?,'running',?,?,?,?)",
                (run_id, a["task_id"], a["contract_hash"], a["round"], n, agent, reviewer, base_sha, iso(self.clock())),
            )
        return self.run(run_id)

    def run(self, run_id: str) -> dict[str, Any]:
        return self._rows("SELECT * FROM pmo_runs WHERE run_id=?", (run_id,))[0]

    def runs(self, task_id: str, contract_hash: str | None = None, round_no: int | None = None) -> list[dict[str, Any]]:
        sql, args = "SELECT * FROM pmo_runs WHERE task_id=?", [task_id]
        if contract_hash is not None:
            sql, args = sql + " AND contract_hash=? AND round=?", [*args, contract_hash, round_no]
        return self._rows(sql + " ORDER BY started_at, attempt", tuple(args))

    def update_run(self, run_id: str, *, result: dict[str, Any] | None = None, **fields: Any) -> dict[str, Any]:
        if result is not None:
            fields["result_json"] = canonical_json(redact_structure({**(self.run(run_id)["result"] or {}), **result}))
        if fields.get("state") not in (None, "running"):
            fields["ended_at"] = iso(self.clock())
        self._run(f"UPDATE pmo_runs SET {','.join(f'{k}=?' for k in fields)} WHERE run_id=?", (*fields.values(), run_id))
        return self.run(run_id)

    def track_record(self, agent: str) -> tuple[int, int]:
        row = self._rows("SELECT COUNT(*) n, SUM(state='verified') ok FROM pmo_runs WHERE agent=? AND state IN ('verified','failed')", (agent,))[0]
        return int(row["ok"] or 0), int(row["n"])

    # ---- outbox ----

    def queue(self, key: str, task_id: str, op: str, payload: dict[str, Any]) -> None:
        now = iso(self.clock())
        self._run(
            "INSERT OR IGNORE INTO tracker_outbox(event_key,task_id,op,payload_json,next_at,created_at) VALUES(?,?,?,?,?,?)",
            (key, task_id, op, canonical_json(redact_structure(payload)), now, now),
        )

    def outbox(self, task_id: str | None = None, status: str | None = None) -> list[dict[str, Any]]:
        where = [(c, v) for c, v in (("task_id", task_id), ("status", status)) if v is not None]
        sql = "SELECT * FROM tracker_outbox" + (" WHERE " + " AND ".join(f"{c}=?" for c, _ in where) if where else "")
        return self._rows(sql + " ORDER BY seq", tuple(v for _, v in where))

    def flush(self, apply: Callable[[dict[str, Any]], None]) -> dict[str, int]:
        """Send queued writes in order. A task's later writes wait for its earlier ones to be confirmed."""
        counts, stuck = {"saved": 0, "waiting": 0, "refused": 0}, set()
        now = self.clock()
        for row in self.outbox():
            if row["status"] == "saved" or row["task_id"] in stuck:
                continue
            if row["status"] == "refused":
                stuck.add(row["task_id"])
                continue
            try:
                if row["next_at"] > iso(now):
                    raise TimeoutError
                apply(row)
            except TimeoutError:
                counts["waiting"] += 1
                stuck.add(row["task_id"])
            except TrackerRejected as exc:
                self._run("UPDATE tracker_outbox SET status='refused', tries=tries+1, last_error=? WHERE seq=?", (redact_text(str(exc)), row["seq"]))
                counts["refused"] += 1
                stuck.add(row["task_id"])
            except TrackerError as exc:
                later = iso(now + dt.timedelta(seconds=min(30 * 2 ** row["tries"], 1800)))
                self._run("UPDATE tracker_outbox SET tries=tries+1, next_at=?, last_error=? WHERE seq=?", (later, redact_text(str(exc)), row["seq"]))
                counts["waiting"] += 1
                stuck.add(row["task_id"])
            else:
                self._run("UPDATE tracker_outbox SET status='saved', tries=tries+1, last_error='', saved_at=? WHERE seq=?", (iso(now), row["seq"]))
                counts["saved"] += 1
        return counts

    def drop_unsent(self, task_id: str) -> None:
        self._run("DELETE FROM tracker_outbox WHERE task_id=? AND status IN ('pending','refused')", (task_id,))

    # ---- last confirmed view of the record ----

    def cache(self, key: str, value: Any) -> None:
        self._run("INSERT OR REPLACE INTO pmo_cache VALUES(?,?,?)", (key, canonical_json(value), iso(self.clock())))

    def cached(self, key: str) -> tuple[Any, str]:
        row = next(iter(self._rows("SELECT * FROM pmo_cache WHERE key=?", (key,))), None)
        return (row["value"], row["saved_at"]) if row else (None, "")
