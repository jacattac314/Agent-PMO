"""Durable SQLite WAL state store with FTS5 search, hash-chained audit logs, and restart recovery."""

from __future__ import annotations

import datetime as dt
import hashlib
import json
import re
import sqlite3
import threading
import uuid
from pathlib import Path
from typing import Any

from hermes.policy import AGENT_ACTORS, State
from hermes.redaction import bound_text, redact_structure, redact_text


def utc_now_iso() -> str:
    return dt.datetime.now(dt.timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")


def canonical_json(obj: Any) -> str:
    return json.dumps(obj, sort_keys=True, separators=(",", ":"), default=str)


def _fts_query(raw: str) -> str:
    """Convert arbitrary user search input into a safe FTS5 token query."""
    tokens = re.findall(r"[A-Za-z0-9_.\-/]+", raw or "")
    if not tokens:
        return ""
    return " AND ".join(f'"{t.replace(chr(34), "")}"*' for t in tokens[:12])


class HermesStore:
    """Thread-safe SQLite (WAL) persistence for Hermes control plane and workers."""

    def __init__(self, db_path: str | Path) -> None:
        self.db_path = Path(db_path)
        if str(db_path) != ":memory:":
            self.db_path.parent.mkdir(parents=True, exist_ok=True)
        self._lock = threading.RLock()
        self._conn = sqlite3.connect(str(db_path), check_same_thread=False)
        self._conn.row_factory = sqlite3.Row
        self._init_schema()

    def close(self) -> None:
        with self._lock:
            self._conn.close()

    def _init_schema(self) -> None:
        with self._lock:
            self._conn.execute("PRAGMA journal_mode=WAL")
            self._conn.execute("PRAGMA synchronous=NORMAL")
            self._conn.execute("PRAGMA foreign_keys=ON")
            self._conn.execute("PRAGMA busy_timeout=5000")
            self._conn.executescript(
                """
                CREATE TABLE IF NOT EXISTS messages (
                    id INTEGER PRIMARY KEY AUTOINCREMENT,
                    ts TEXT NOT NULL,
                    role TEXT NOT NULL,
                    sender TEXT NOT NULL,
                    project TEXT DEFAULT '',
                    node_id TEXT DEFAULT '',
                    content TEXT NOT NULL,
                    details_json TEXT DEFAULT '{}',
                    trace_id TEXT DEFAULT ''
                );

                CREATE VIRTUAL TABLE IF NOT EXISTS messages_fts USING fts5(
                    content,
                    project,
                    sender,
                    content='messages',
                    content_rowid='id'
                );

                CREATE TRIGGER IF NOT EXISTS messages_ai AFTER INSERT ON messages BEGIN
                    INSERT INTO messages_fts(rowid, content, project, sender)
                    VALUES (new.id, new.content, new.project, new.sender);
                END;

                CREATE TRIGGER IF NOT EXISTS messages_ad AFTER DELETE ON messages BEGIN
                    INSERT INTO messages_fts(messages_fts, rowid, content, project, sender)
                    VALUES ('delete', old.id, old.content, old.project, old.sender);
                END;

                CREATE TABLE IF NOT EXISTS checklists (
                    seq INTEGER PRIMARY KEY AUTOINCREMENT,
                    item_id TEXT UNIQUE NOT NULL,
                    project TEXT NOT NULL,
                    title TEXT NOT NULL,
                    agent TEXT NOT NULL DEFAULT 'auto',
                    node_id TEXT NOT NULL DEFAULT 'mac-studio',
                    status TEXT NOT NULL DEFAULT 'pending',
                    worktree_path TEXT DEFAULT '',
                    branch TEXT DEFAULT '',
                    last_result TEXT DEFAULT '',
                    evidence_json TEXT DEFAULT '{}',
                    created_at TEXT NOT NULL,
                    updated_at TEXT NOT NULL
                );

                CREATE VIRTUAL TABLE IF NOT EXISTS checklists_fts USING fts5(
                    title,
                    project,
                    last_result,
                    content='checklists',
                    content_rowid='seq'
                );

                CREATE TRIGGER IF NOT EXISTS checklists_ai AFTER INSERT ON checklists BEGIN
                    INSERT INTO checklists_fts(rowid, title, project, last_result)
                    VALUES (new.seq, new.title, new.project, new.last_result);
                END;

                CREATE TRIGGER IF NOT EXISTS checklists_ad AFTER DELETE ON checklists BEGIN
                    INSERT INTO checklists_fts(checklists_fts, rowid, title, project, last_result)
                    VALUES ('delete', old.seq, old.title, old.project, old.last_result);
                END;

                CREATE TRIGGER IF NOT EXISTS checklists_au AFTER UPDATE ON checklists BEGIN
                    INSERT INTO checklists_fts(checklists_fts, rowid, title, project, last_result)
                    VALUES ('delete', old.seq, old.title, old.project, old.last_result);
                    INSERT INTO checklists_fts(rowid, title, project, last_result)
                    VALUES (new.seq, new.title, new.project, new.last_result);
                END;

                CREATE TABLE IF NOT EXISTS jobs (
                    job_id TEXT PRIMARY KEY,
                    idempotency_key TEXT UNIQUE,
                    project TEXT NOT NULL,
                    node_id TEXT NOT NULL,
                    action TEXT NOT NULL,
                    sensitive INTEGER NOT NULL DEFAULT 1,
                    state TEXT NOT NULL,
                    payload_json TEXT NOT NULL,
                    payload_hash TEXT NOT NULL,
                    approval_id TEXT DEFAULT '',
                    evidence_json TEXT DEFAULT '{}',
                    error TEXT DEFAULT '',
                    created_at TEXT NOT NULL,
                    updated_at TEXT NOT NULL
                );

                CREATE TABLE IF NOT EXISTS approvals (
                    approval_id TEXT PRIMARY KEY,
                    job_id TEXT NOT NULL,
                    action TEXT NOT NULL,
                    project TEXT NOT NULL,
                    device TEXT NOT NULL,
                    payload_hash TEXT NOT NULL,
                    decision TEXT NOT NULL,
                    actor TEXT DEFAULT '',
                    reason TEXT DEFAULT '',
                    expires_at TEXT NOT NULL,
                    decided_at TEXT DEFAULT '',
                    created_at TEXT NOT NULL
                );

                CREATE TABLE IF NOT EXISTS nodes (
                    node_id TEXT PRIMARY KEY,
                    role TEXT NOT NULL,
                    platform TEXT NOT NULL,
                    url TEXT NOT NULL,
                    tailscale_url TEXT DEFAULT '',
                    capabilities_json TEXT DEFAULT '[]',
                    projects_json TEXT DEFAULT '[]',
                    online INTEGER NOT NULL DEFAULT 0,
                    last_seen TEXT DEFAULT '',
                    last_error TEXT DEFAULT ''
                );

                CREATE TABLE IF NOT EXISTS quota_state (
                    agent TEXT PRIMARY KEY,
                    exhausted INTEGER NOT NULL DEFAULT 0,
                    reason TEXT DEFAULT '',
                    updated_at TEXT NOT NULL,
                    cooldown_until TEXT DEFAULT ''
                );

                CREATE TABLE IF NOT EXISTS audit_log (
                    seq INTEGER PRIMARY KEY AUTOINCREMENT,
                    ts TEXT NOT NULL,
                    event_type TEXT NOT NULL,
                    actor TEXT NOT NULL,
                    project TEXT DEFAULT '',
                    node_id TEXT DEFAULT '',
                    job_id TEXT DEFAULT '',
                    details_json TEXT NOT NULL,
                    prev_hash TEXT NOT NULL,
                    entry_hash TEXT NOT NULL
                );

                CREATE TABLE IF NOT EXISTS traces (
                    span_id TEXT PRIMARY KEY,
                    trace_id TEXT NOT NULL,
                    parent_span_id TEXT DEFAULT '',
                    operation TEXT NOT NULL,
                    agent TEXT DEFAULT '',
                    node_id TEXT DEFAULT '',
                    project TEXT DEFAULT '',
                    status TEXT NOT NULL,
                    exit_code INTEGER,
                    failover_from TEXT DEFAULT '',
                    duration_ms REAL NOT NULL,
                    attributes_json TEXT DEFAULT '{}',
                    started_at TEXT NOT NULL,
                    ended_at TEXT NOT NULL
                );

                CREATE TABLE IF NOT EXISTS notification_events (
                    event_key TEXT PRIMARY KEY,
                    channel TEXT NOT NULL,
                    payload_json TEXT NOT NULL,
                    sent_at TEXT NOT NULL
                );

                CREATE TABLE IF NOT EXISTS aeil_attempts (
                    attempt_id TEXT PRIMARY KEY,
                    job_key TEXT NOT NULL,
                    project TEXT NOT NULL,
                    iteration INTEGER NOT NULL,
                    status TEXT NOT NULL,
                    implementer TEXT DEFAULT '',
                    auditor TEXT DEFAULT '',
                    worktree_path TEXT DEFAULT '',
                    commit_sha TEXT DEFAULT '',
                    manifest_sha256 TEXT DEFAULT '',
                    summary_json TEXT DEFAULT '{}',
                    error TEXT DEFAULT '',
                    created_at TEXT NOT NULL,
                    updated_at TEXT NOT NULL
                );

                CREATE TABLE IF NOT EXISTS heartbeat_state (
                    project TEXT PRIMARY KEY,
                    enabled INTEGER NOT NULL DEFAULT 0,
                    active_job_id TEXT DEFAULT '',
                    consecutive_failures INTEGER NOT NULL DEFAULT 0,
                    last_blocker TEXT DEFAULT '',
                    last_tick_at TEXT DEFAULT '',
                    checkpoint_json TEXT DEFAULT '{}'
                );

                CREATE TABLE IF NOT EXISTS worktrees (
                    worktree_id TEXT PRIMARY KEY,
                    project TEXT NOT NULL,
                    branch TEXT NOT NULL,
                    path TEXT NOT NULL,
                    base_branch TEXT NOT NULL,
                    item_id TEXT DEFAULT '',
                    status TEXT NOT NULL,
                    approval_id TEXT DEFAULT '',
                    diff_summary TEXT DEFAULT '',
                    check_evidence_json TEXT DEFAULT '{}',
                    created_at TEXT NOT NULL,
                    updated_at TEXT NOT NULL
                );

                CREATE INDEX IF NOT EXISTS idx_messages_project_id ON messages(project, id);
                CREATE INDEX IF NOT EXISTS idx_checklists_project_seq ON checklists(project, seq);
                CREATE INDEX IF NOT EXISTS idx_jobs_state_node_project_created ON jobs(state, node_id, project, created_at);
                CREATE INDEX IF NOT EXISTS idx_approvals_decision_created ON approvals(decision, created_at);
                CREATE INDEX IF NOT EXISTS idx_approvals_job_id ON approvals(job_id);
                CREATE INDEX IF NOT EXISTS idx_traces_started_at ON traces(started_at);
                CREATE INDEX IF NOT EXISTS idx_aeil_attempts_job_iter ON aeil_attempts(job_key, iteration);
                CREATE INDEX IF NOT EXISTS idx_worktrees_project_created ON worktrees(project, created_at);
                """
            )
            self._conn.commit()

    def recover_on_startup(self) -> dict[str, int]:
        """Mark ambiguous in-flight jobs/attempts interrupted on crash restart (never blind-replay)."""
        now = utc_now_iso()
        with self._lock:
            jobs_cur = self._conn.execute(
                "UPDATE jobs SET state='interrupted', error='hub_restarted_mid_run', updated_at=? WHERE state='running'",
                (now,),
            )
            aeil_cur = self._conn.execute(
                "UPDATE aeil_attempts SET status='interrupted', error='restarted_mid_run', updated_at=? WHERE status='running'",
                (now,),
            )
            self._conn.commit()
            interrupted_jobs = jobs_cur.rowcount
            interrupted_aeil = aeil_cur.rowcount
        if interrupted_jobs or interrupted_aeil:
            self.append_audit(
                event_type="startup_recovery",
                actor="system",
                details={"interrupted_jobs": interrupted_jobs, "interrupted_aeil": interrupted_aeil},
            )
        return {"interrupted_jobs": interrupted_jobs, "interrupted_aeil": interrupted_aeil}

    def backup_to(self, dest_path: str | Path) -> Path:
        """Create a consistent online SQLite backup."""
        dest = Path(dest_path)
        dest.parent.mkdir(parents=True, exist_ok=True)
        with self._lock:
            target = sqlite3.connect(str(dest))
            try:
                self._conn.backup(target)
            finally:
                target.close()
        return dest

    # ---- Messages & FTS5 search ----

    def add_message(
        self,
        *,
        role: str,
        sender: str,
        content: str,
        project: str = "",
        node_id: str = "",
        details: dict[str, Any] | None = None,
        trace_id: str = "",
        max_chars: int = 4000,
    ) -> dict[str, Any]:
        ts = utc_now_iso()
        redacted_content = bound_text(redact_text(content), max_chars)
        redacted_details = redact_structure(details or {}, max_str_chars=2000)
        with self._lock:
            cur = self._conn.execute(
                """
                INSERT INTO messages(ts, role, sender, project, node_id, content, details_json, trace_id)
                VALUES (?, ?, ?, ?, ?, ?, ?, ?)
                """,
                (ts, role, sender, project, node_id, redacted_content, canonical_json(redacted_details), trace_id),
            )
            self._conn.commit()
            msg_id = cur.lastrowid
        return {
            "id": msg_id,
            "ts": ts,
            "role": role,
            "sender": sender,
            "project": project,
            "node_id": node_id,
            "content": redacted_content,
            "details": redacted_details,
            "trace_id": trace_id,
        }

    def get_history(self, limit: int = 100, project: str | None = None) -> list[dict[str, Any]]:
        limit = max(1, min(limit, 500))
        with self._lock:
            if project:
                rows = self._conn.execute(
                    "SELECT * FROM messages WHERE project=? ORDER BY id DESC LIMIT ?",
                    (project, limit),
                ).fetchall()
            else:
                rows = self._conn.execute(
                    "SELECT * FROM messages ORDER BY id DESC LIMIT ?",
                    (limit,),
                ).fetchall()
        result = []
        for row in reversed(rows):
            result.append(
                {
                    "id": row["id"],
                    "ts": row["ts"],
                    "role": row["role"],
                    "sender": row["sender"],
                    "project": row["project"],
                    "node_id": row["node_id"],
                    "content": row["content"],
                    "details": json.loads(row["details_json"] or "{}"),
                    "trace_id": row["trace_id"],
                }
            )
        return result

    def clear_history(self) -> int:
        with self._lock:
            cur = self._conn.execute("DELETE FROM messages")
            self._conn.execute("DELETE FROM quota_state")
            self._conn.commit()
            return cur.rowcount

    def count_messages(self) -> int:
        with self._lock:
            return int(self._conn.execute("SELECT COUNT(*) FROM messages").fetchone()[0])

    def search(
        self,
        query: str,
        *,
        scope: str = "all",
        project: str | None = None,
        limit: int = 20,
    ) -> dict[str, list[dict[str, Any]]]:
        """Full-text search across transcripts and checklists via SQLite FTS5."""
        fts = _fts_query(query)
        if not fts:
            return {"messages": [], "checklists": []}
        limit = max(1, min(limit, 100))
        messages_hits: list[dict[str, Any]] = []
        checklist_hits: list[dict[str, Any]] = []
        with self._lock:
            if scope in ("all", "messages"):
                sql = """
                    SELECT m.*, bm25(messages_fts) AS rank
                    FROM messages_fts
                    JOIN messages m ON m.id = messages_fts.rowid
                    WHERE messages_fts MATCH ?
                """
                params: list[Any] = [fts]
                if project:
                    sql += " AND m.project = ?"
                    params.append(project)
                sql += " ORDER BY rank, m.id DESC LIMIT ?"
                params.append(limit)
                for row in self._conn.execute(sql, params).fetchall():
                    messages_hits.append(
                        {
                            "id": row["id"],
                            "ts": row["ts"],
                            "role": row["role"],
                            "sender": row["sender"],
                            "project": row["project"],
                            "node_id": row["node_id"],
                            "content": row["content"],
                        }
                    )
            if scope in ("all", "checklists"):
                sql = """
                    SELECT c.*, bm25(checklists_fts) AS rank
                    FROM checklists_fts
                    JOIN checklists c ON c.seq = checklists_fts.rowid
                    WHERE checklists_fts MATCH ?
                """
                params = [fts]
                if project:
                    sql += " AND c.project = ?"
                    params.append(project)
                sql += " ORDER BY rank, c.seq DESC LIMIT ?"
                params.append(limit)
                for row in self._conn.execute(sql, params).fetchall():
                    checklist_hits.append(self._row_to_checklist(row))
        return {"messages": messages_hits, "checklists": checklist_hits}

    # ---- Checklists ----

    @staticmethod
    def _row_to_checklist(row: sqlite3.Row) -> dict[str, Any]:
        return {
            "id": row["item_id"],
            "project": row["project"],
            "title": row["title"],
            "agent": row["agent"],
            "node_id": row["node_id"],
            "status": row["status"],
            "worktree_path": row["worktree_path"],
            "branch": row["branch"],
            "last_result": row["last_result"],
            "evidence": json.loads(row["evidence_json"] or "{}"),
            "created_at": row["created_at"],
            "updated_at": row["updated_at"],
        }

    def add_checklist_item(
        self,
        *,
        project: str,
        title: str,
        agent: str = "auto",
        node_id: str = "mac-studio",
        item_id: str | None = None,
    ) -> dict[str, Any]:
        now = utc_now_iso()
        cid = item_id or f"chk-{uuid.uuid4().hex[:10]}"
        with self._lock:
            self._conn.execute(
                """
                INSERT INTO checklists(item_id, project, title, agent, node_id, status, created_at, updated_at)
                VALUES (?, ?, ?, ?, ?, 'pending', ?, ?)
                """,
                (cid, project, title.strip(), agent, node_id, now, now),
            )
            self._conn.commit()
            row = self._conn.execute("SELECT * FROM checklists WHERE item_id=?", (cid,)).fetchone()
        return self._row_to_checklist(row)

    def list_checklist(self, project: str) -> list[dict[str, Any]]:
        with self._lock:
            rows = self._conn.execute(
                "SELECT * FROM checklists WHERE project=? ORDER BY seq ASC",
                (project,),
            ).fetchall()
        return [self._row_to_checklist(r) for r in rows]

    def get_checklist_item(self, project: str, item_id: str) -> dict[str, Any] | None:
        with self._lock:
            row = self._conn.execute(
                "SELECT * FROM checklists WHERE project=? AND item_id=?",
                (project, item_id),
            ).fetchone()
        return self._row_to_checklist(row) if row else None

    def update_checklist_item(
        self,
        project: str,
        item_id: str,
        *,
        title: str | None = None,
        agent: str | None = None,
        node_id: str | None = None,
        status: str | None = None,
        worktree_path: str | None = None,
        branch: str | None = None,
        last_result: str | None = None,
        evidence: dict[str, Any] | None = None,
    ) -> dict[str, Any] | None:
        fields: list[str] = []
        values: list[Any] = []
        if title is not None:
            fields.append("title=?")
            values.append(title.strip())
        if agent is not None:
            fields.append("agent=?")
            values.append(agent)
        if node_id is not None:
            fields.append("node_id=?")
            values.append(node_id)
        if status is not None:
            fields.append("status=?")
            values.append(status)
        if worktree_path is not None:
            fields.append("worktree_path=?")
            values.append(worktree_path)
        if branch is not None:
            fields.append("branch=?")
            values.append(branch)
        if last_result is not None:
            fields.append("last_result=?")
            values.append(bound_text(redact_text(last_result), 2000))
        if evidence is not None:
            fields.append("evidence_json=?")
            values.append(canonical_json(redact_structure(evidence, max_str_chars=2000)))
        if not fields:
            return self.get_checklist_item(project, item_id)
        fields.append("updated_at=?")
        values.append(utc_now_iso())
        values.extend([project, item_id])
        with self._lock:
            self._conn.execute(
                f"UPDATE checklists SET {', '.join(fields)} WHERE project=? AND item_id=?",
                values,
            )
            self._conn.commit()
            row = self._conn.execute(
                "SELECT * FROM checklists WHERE project=? AND item_id=?",
                (project, item_id),
            ).fetchone()
        return self._row_to_checklist(row) if row else None

    def delete_checklist_item(self, project: str, item_id: str) -> bool:
        with self._lock:
            cur = self._conn.execute(
                "DELETE FROM checklists WHERE project=? AND item_id=?",
                (project, item_id),
            )
            self._conn.commit()
            return cur.rowcount > 0

    # ---- Jobs & Approvals ----

    @staticmethod
    def _row_to_job(row: sqlite3.Row) -> dict[str, Any]:
        return {
            "job_id": row["job_id"],
            "idempotency_key": row["idempotency_key"],
            "project": row["project"],
            "node_id": row["node_id"],
            "action": row["action"],
            "sensitive": bool(row["sensitive"]),
            "state": row["state"],
            "payload": json.loads(row["payload_json"] or "{}"),
            "payload_hash": row["payload_hash"],
            "approval_id": row["approval_id"],
            "evidence": json.loads(row["evidence_json"] or "{}"),
            "error": row["error"],
            "created_at": row["created_at"],
            "updated_at": row["updated_at"],
        }

    def create_or_get_job(
        self,
        *,
        project: str,
        node_id: str,
        action: str,
        payload: dict[str, Any],
        sensitive: bool,
        state: str,
        idempotency_key: str | None = None,
        job_id: str | None = None,
    ) -> tuple[dict[str, Any], bool]:
        """Idempotently create a job. Returns (job_dict, created_bool)."""
        now = utc_now_iso()
        redacted_payload = redact_structure(payload)
        payload_json = canonical_json(redacted_payload)
        payload_hash = hashlib.sha256(payload_json.encode("utf-8")).hexdigest()
        with self._lock:
            if idempotency_key:
                existing = self._conn.execute(
                    "SELECT * FROM jobs WHERE idempotency_key=?",
                    (idempotency_key,),
                ).fetchone()
                if existing:
                    return self._row_to_job(existing), False
            jid = job_id or f"job-{uuid.uuid4().hex[:12]}"
            existing_by_id = self._conn.execute("SELECT * FROM jobs WHERE job_id=?", (jid,)).fetchone()
            if existing_by_id:
                return self._row_to_job(existing_by_id), False
            self._conn.execute(
                """
                INSERT INTO jobs(
                    job_id, idempotency_key, project, node_id, action, sensitive,
                    state, payload_json, payload_hash, created_at, updated_at
                )
                VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
                """,
                (jid, idempotency_key, project, node_id, action, int(sensitive), state, payload_json, payload_hash, now, now),
            )
            self._conn.commit()
            row = self._conn.execute("SELECT * FROM jobs WHERE job_id=?", (jid,)).fetchone()
        return self._row_to_job(row), True

    def get_job(self, job_id: str) -> dict[str, Any] | None:
        with self._lock:
            row = self._conn.execute("SELECT * FROM jobs WHERE job_id=?", (job_id,)).fetchone()
        return self._row_to_job(row) if row else None

    def list_jobs(self, *, state: str | None = None, node_id: str | None = None, project: str | None = None) -> list[dict[str, Any]]:
        clauses: list[str] = []
        params: list[Any] = []
        if state:
            clauses.append("state=?")
            params.append(state)
        if node_id:
            clauses.append("node_id=?")
            params.append(node_id)
        if project:
            clauses.append("project=?")
            params.append(project)
        sql = "SELECT * FROM jobs"
        if clauses:
            sql += " WHERE " + " AND ".join(clauses)
        sql += " ORDER BY created_at ASC"
        with self._lock:
            rows = self._conn.execute(sql, params).fetchall()
        return [self._row_to_job(r) for r in rows]

    def start_job(self, job_id: str) -> bool:
        """Mark a job as running. Returns False if it is already running or finished, so only one caller runs it."""
        busy = (State.RUNNING, State.VERIFIED, State.UNVERIFIED, State.DENIED, State.EXPIRED)
        with self._lock:
            cur = self._conn.execute(
                f"UPDATE jobs SET state=?, updated_at=? WHERE job_id=? AND state NOT IN ({','.join('?' * len(busy))})",
                (State.RUNNING.value, utc_now_iso(), job_id, *(state.value for state in busy)),
            )
            self._conn.commit()
        return cur.rowcount == 1

    def update_job(
        self,
        job_id: str,
        *,
        state: str | None = None,
        approval_id: str | None = None,
        evidence: dict[str, Any] | None = None,
        error: str | None = None,
    ) -> dict[str, Any] | None:
        fields: list[str] = []
        params: list[Any] = []
        if state is not None:
            fields.append("state=?")
            params.append(state)
        if approval_id is not None:
            fields.append("approval_id=?")
            params.append(approval_id)
        if evidence is not None:
            fields.append("evidence_json=?")
            params.append(canonical_json(redact_structure(evidence, max_str_chars=2000)))
        if error is not None:
            fields.append("error=?")
            params.append(redact_text(error))
        if not fields:
            return self.get_job(job_id)
        fields.append("updated_at=?")
        params.append(utc_now_iso())
        params.append(job_id)
        with self._lock:
            self._conn.execute(f"UPDATE jobs SET {', '.join(fields)} WHERE job_id=?", params)
            self._conn.commit()
            row = self._conn.execute("SELECT * FROM jobs WHERE job_id=?", (job_id,)).fetchone()
        return self._row_to_job(row) if row else None

    @staticmethod
    def _row_to_approval(row: sqlite3.Row) -> dict[str, Any]:
        return {
            "approval_id": row["approval_id"],
            "job_id": row["job_id"],
            "action": row["action"],
            "project": row["project"],
            "device": row["device"],
            "payload_hash": row["payload_hash"],
            "decision": row["decision"],
            "actor": row["actor"],
            "reason": row["reason"],
            "expires_at": row["expires_at"],
            "decided_at": row["decided_at"],
            "created_at": row["created_at"],
        }

    def create_approval(
        self,
        *,
        job_id: str,
        action: str,
        project: str,
        device: str,
        payload_hash: str,
        ttl_seconds: int = 900,
        now: dt.datetime | None = None,
    ) -> dict[str, Any]:
        now_dt = now or dt.datetime.now(dt.timezone.utc)
        created_at = now_dt.strftime("%Y-%m-%dT%H:%M:%SZ")
        expires_at = (now_dt + dt.timedelta(seconds=ttl_seconds)).strftime("%Y-%m-%dT%H:%M:%SZ")
        aid = f"apr-{uuid.uuid4().hex[:10]}"
        with self._lock:
            self._conn.execute(
                """
                INSERT INTO approvals(
                    approval_id, job_id, action, project, device, payload_hash,
                    decision, expires_at, created_at
                )
                VALUES (?, ?, ?, ?, ?, ?, 'pending', ?, ?)
                """,
                (aid, job_id, action, project, device, payload_hash, expires_at, created_at),
            )
            self._conn.execute(
                "UPDATE jobs SET approval_id=?, updated_at=? WHERE job_id=?",
                (aid, created_at, job_id),
            )
            self._conn.commit()
            row = self._conn.execute("SELECT * FROM approvals WHERE approval_id=?", (aid,)).fetchone()
        return self._row_to_approval(row)

    def get_approval(self, approval_id: str) -> dict[str, Any] | None:
        with self._lock:
            row = self._conn.execute("SELECT * FROM approvals WHERE approval_id=?", (approval_id,)).fetchone()
        return self._row_to_approval(row) if row else None

    def list_approvals(self, decision: str | None = None) -> list[dict[str, Any]]:
        with self._lock:
            if decision:
                rows = self._conn.execute(
                    "SELECT * FROM approvals WHERE decision=? ORDER BY created_at DESC",
                    (decision,),
                ).fetchall()
            else:
                rows = self._conn.execute("SELECT * FROM approvals ORDER BY created_at DESC").fetchall()
        return [self._row_to_approval(r) for r in rows]

    def decide_approval(
        self,
        approval_id: str,
        *,
        decision: str,
        actor: str,
        reason: str = "",
        now: dt.datetime | None = None,
    ) -> dict[str, Any] | None:
        if decision not in ("approved", "denied", "expired"):
            raise ValueError(f"Unsupported approval decision: {decision}")
        now_dt = now or dt.datetime.now(dt.timezone.utc)
        now_iso = now_dt.strftime("%Y-%m-%dT%H:%M:%SZ")
        with self._lock:
            row = self._conn.execute("SELECT * FROM approvals WHERE approval_id=?", (approval_id,)).fetchone()
            if not row:
                return None
            if row["decision"] != "pending":
                return self._row_to_approval(row)
            if decision == "approved" and (not actor.strip() or actor.strip().lower() in AGENT_ACTORS):
                return self._row_to_approval(row)
            expires_dt = dt.datetime.strptime(row["expires_at"], "%Y-%m-%dT%H:%M:%SZ").replace(tzinfo=dt.timezone.utc)
            effective_decision = decision
            effective_reason = reason
            if decision == "approved" and now_dt > expires_dt:
                effective_decision = "expired"
                effective_reason = reason or "approval expired before decision"
            self._conn.execute(
                "UPDATE approvals SET decision=?, actor=?, reason=?, decided_at=? WHERE approval_id=? AND decision='pending'",
                (effective_decision, actor, redact_text(effective_reason), now_iso, approval_id),
            )
            self._conn.commit()
            updated = self._conn.execute("SELECT * FROM approvals WHERE approval_id=?", (approval_id,)).fetchone()
        return self._row_to_approval(updated)

    # ---- Nodes ----

    def upsert_node(self, node: dict[str, Any]) -> dict[str, Any]:
        with self._lock:
            self._conn.execute(
                """
                INSERT INTO nodes(node_id, role, platform, url, tailscale_url, capabilities_json, projects_json, online, last_seen, last_error)
                VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
                ON CONFLICT(node_id) DO UPDATE SET
                    role=excluded.role,
                    platform=excluded.platform,
                    url=excluded.url,
                    tailscale_url=excluded.tailscale_url,
                    capabilities_json=excluded.capabilities_json,
                    projects_json=excluded.projects_json,
                    online=excluded.online,
                    last_seen=excluded.last_seen,
                    last_error=excluded.last_error
                """,
                (
                    node["node_id"],
                    node.get("role", "worker"),
                    node.get("platform", "unknown"),
                    node.get("url", ""),
                    node.get("tailscale_url", ""),
                    canonical_json(node.get("capabilities", [])),
                    canonical_json(node.get("projects", [])),
                    int(bool(node.get("online", False))),
                    node.get("last_seen", ""),
                    redact_text(node.get("last_error", "")),
                ),
            )
            self._conn.commit()
        return self.get_node(node["node_id"])  # type: ignore[return-value]

    def set_node_status(self, node_id: str, *, online: bool, last_error: str = "") -> dict[str, Any] | None:
        now = utc_now_iso()
        with self._lock:
            if online:
                self._conn.execute(
                    "UPDATE nodes SET online=1, last_seen=?, last_error=? WHERE node_id=?",
                    (now, redact_text(last_error), node_id),
                )
            else:
                self._conn.execute(
                    "UPDATE nodes SET online=0, last_error=? WHERE node_id=?",
                    (redact_text(last_error), node_id),
                )
            self._conn.commit()
        return self.get_node(node_id)

    def get_node(self, node_id: str) -> dict[str, Any] | None:
        with self._lock:
            row = self._conn.execute("SELECT * FROM nodes WHERE node_id=?", (node_id,)).fetchone()
        if not row:
            return None
        return {
            "node_id": row["node_id"],
            "role": row["role"],
            "platform": row["platform"],
            "url": row["url"],
            "tailscale_url": row["tailscale_url"],
            "capabilities": json.loads(row["capabilities_json"] or "[]"),
            "projects": json.loads(row["projects_json"] or "[]"),
            "online": bool(row["online"]),
            "last_seen": row["last_seen"],
            "last_error": row["last_error"],
        }

    def list_nodes(self) -> list[dict[str, Any]]:
        with self._lock:
            rows = self._conn.execute("SELECT * FROM nodes ORDER BY node_id ASC").fetchall()
        return [
            {
                "node_id": row["node_id"],
                "role": row["role"],
                "platform": row["platform"],
                "url": row["url"],
                "tailscale_url": row["tailscale_url"],
                "capabilities": json.loads(row["capabilities_json"] or "[]"),
                "projects": json.loads(row["projects_json"] or "[]"),
                "online": bool(row["online"]),
                "last_seen": row["last_seen"],
                "last_error": row["last_error"],
            }
            for row in rows
        ]

    # ---- Quota State ----

    def mark_agent_exhausted(self, agent: str, *, reason: str = "", cooldown_seconds: int = 3600, now: dt.datetime | None = None) -> None:
        now_dt = now or dt.datetime.now(dt.timezone.utc)
        cooldown_until = (now_dt + dt.timedelta(seconds=cooldown_seconds)).strftime("%Y-%m-%dT%H:%M:%SZ")
        with self._lock:
            self._conn.execute(
                """
                INSERT INTO quota_state(agent, exhausted, reason, updated_at, cooldown_until)
                VALUES (?, 1, ?, ?, ?)
                ON CONFLICT(agent) DO UPDATE SET
                    exhausted=1, reason=excluded.reason, updated_at=excluded.updated_at, cooldown_until=excluded.cooldown_until
                """,
                (agent, redact_text(reason), now_dt.strftime("%Y-%m-%dT%H:%M:%SZ"), cooldown_until),
            )
            self._conn.commit()

    def clear_agent_exhaustion(self, agent: str | None = None) -> None:
        with self._lock:
            if agent:
                self._conn.execute("DELETE FROM quota_state WHERE agent=?", (agent,))
            else:
                self._conn.execute("DELETE FROM quota_state")
            self._conn.commit()

    def exhausted_agents(self, now: dt.datetime | None = None) -> set[str]:
        now_dt = now or dt.datetime.now(dt.timezone.utc)
        out: set[str] = set()
        with self._lock:
            rows = self._conn.execute("SELECT agent, exhausted, cooldown_until FROM quota_state WHERE exhausted=1").fetchall()
        for row in rows:
            until = row["cooldown_until"]
            if until:
                until_dt = dt.datetime.strptime(until, "%Y-%m-%dT%H:%M:%SZ").replace(tzinfo=dt.timezone.utc)
                if now_dt >= until_dt:
                    continue
            out.add(row["agent"])
        return out

    # ---- Tamper-Evident Hash-Chained Audit Log ----

    def append_audit(
        self,
        *,
        event_type: str,
        actor: str,
        project: str = "",
        node_id: str = "",
        job_id: str = "",
        details: dict[str, Any] | None = None,
    ) -> dict[str, Any]:
        redacted = redact_structure(details or {}, strip_sensitive_keys=True, max_str_chars=1000)
        details_json = canonical_json(redacted)
        with self._lock:
            if self._conn.in_transaction:
                self._conn.commit()
            self._conn.execute("BEGIN IMMEDIATE")
            try:
                ts = utc_now_iso()
                prev = self._conn.execute("SELECT entry_hash FROM audit_log ORDER BY seq DESC LIMIT 1").fetchone()
                prev_hash = prev["entry_hash"] if prev else "0" * 64
                payload = f"{prev_hash}|{ts}|{event_type}|{actor}|{project}|{node_id}|{job_id}|{details_json}"
                entry_hash = hashlib.sha256(payload.encode("utf-8")).hexdigest()
                cur = self._conn.execute(
                    """
                    INSERT INTO audit_log(ts, event_type, actor, project, node_id, job_id, details_json, prev_hash, entry_hash)
                    VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?)
                    """,
                    (ts, event_type, actor, project, node_id, job_id, details_json, prev_hash, entry_hash),
                )
                seq = cur.lastrowid
                self._conn.commit()
            except Exception:
                if self._conn.in_transaction:
                    self._conn.rollback()
                raise
        return {
            "seq": seq,
            "ts": ts,
            "event_type": event_type,
            "actor": actor,
            "project": project,
            "node_id": node_id,
            "job_id": job_id,
            "details": redacted,
            "prev_hash": prev_hash,
            "entry_hash": entry_hash,
        }

    def list_audit(self, limit: int = 100) -> list[dict[str, Any]]:
        limit = max(1, min(limit, 500))
        with self._lock:
            rows = self._conn.execute("SELECT * FROM audit_log ORDER BY seq DESC LIMIT ?", (limit,)).fetchall()
        return [
            {
                "seq": r["seq"],
                "ts": r["ts"],
                "event_type": r["event_type"],
                "actor": r["actor"],
                "project": r["project"],
                "node_id": r["node_id"],
                "job_id": r["job_id"],
                "details": json.loads(r["details_json"] or "{}"),
                "prev_hash": r["prev_hash"],
                "entry_hash": r["entry_hash"],
            }
            for r in reversed(rows)
        ]

    def verify_audit_chain(self) -> tuple[bool, int, list[str]]:
        """Recompute every SHA-256 chain link to detect tampering or gaps."""
        errors: list[str] = []
        with self._lock:
            rows = self._conn.execute("SELECT * FROM audit_log ORDER BY seq ASC").fetchall()
        expected_prev = "0" * 64
        for r in rows:
            if r["prev_hash"] != expected_prev:
                errors.append(f"seq {r['seq']}: prev_hash mismatch")
            payload = (
                f"{r['prev_hash']}|{r['ts']}|{r['event_type']}|{r['actor']}|"
                f"{r['project']}|{r['node_id']}|{r['job_id']}|{r['details_json']}"
            )
            computed = hashlib.sha256(payload.encode("utf-8")).hexdigest()
            if computed != r["entry_hash"]:
                errors.append(f"seq {r['seq']}: entry_hash tampered")
            expected_prev = r["entry_hash"]
        return len(errors) == 0, len(rows), errors

    # ---- Traces ----

    def record_span(self, span: dict[str, Any]) -> None:
        safe_attrs = redact_structure(span.get("attributes", {}), strip_sensitive_keys=True, max_str_chars=500)
        with self._lock:
            self._conn.execute(
                """
                INSERT OR REPLACE INTO traces(
                    span_id, trace_id, parent_span_id, operation, agent, node_id, project,
                    status, exit_code, failover_from, duration_ms, attributes_json, started_at, ended_at
                )
                VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
                """,
                (
                    span["span_id"],
                    span["trace_id"],
                    span.get("parent_span_id", ""),
                    span["operation"],
                    span.get("agent", ""),
                    span.get("node_id", ""),
                    span.get("project", ""),
                    span.get("status", "ok"),
                    span.get("exit_code"),
                    span.get("failover_from", ""),
                    float(span.get("duration_ms", 0.0)),
                    canonical_json(safe_attrs),
                    span["started_at"],
                    span["ended_at"],
                ),
            )
            self._conn.commit()

    def list_traces(self, limit: int = 100) -> list[dict[str, Any]]:
        limit = max(1, min(limit, 500))
        with self._lock:
            rows = self._conn.execute("SELECT * FROM traces ORDER BY started_at DESC LIMIT ?", (limit,)).fetchall()
        return [
            {
                "span_id": r["span_id"],
                "trace_id": r["trace_id"],
                "parent_span_id": r["parent_span_id"],
                "operation": r["operation"],
                "agent": r["agent"],
                "node_id": r["node_id"],
                "project": r["project"],
                "status": r["status"],
                "exit_code": r["exit_code"],
                "failover_from": r["failover_from"],
                "duration_ms": r["duration_ms"],
                "attributes": json.loads(r["attributes_json"] or "{}"),
                "started_at": r["started_at"],
                "ended_at": r["ended_at"],
            }
            for r in rows
        ]

    # ---- Notifications dedup ----

    def record_notification_once(self, event_key: str, channel: str, payload: dict[str, Any]) -> bool:
        """Returns True if inserted (new event), False if duplicate."""
        now = utc_now_iso()
        with self._lock:
            cur = self._conn.execute(
                "INSERT OR IGNORE INTO notification_events(event_key, channel, payload_json, sent_at) VALUES (?, ?, ?, ?)",
                (event_key, channel, canonical_json(redact_structure(payload)), now),
            )
            self._conn.commit()
            return cur.rowcount == 1

    # ---- AEIL attempts ----

    def record_aeil_attempt(
        self,
        *,
        attempt_id: str,
        job_key: str,
        project: str,
        iteration: int,
        status: str,
        implementer: str = "",
        auditor: str = "",
        worktree_path: str = "",
        commit_sha: str = "",
        manifest_sha256: str = "",
        summary: dict[str, Any] | None = None,
        error: str = "",
    ) -> None:
        now = utc_now_iso()
        with self._lock:
            self._conn.execute(
                """
                INSERT INTO aeil_attempts(
                    attempt_id, job_key, project, iteration, status, implementer, auditor,
                    worktree_path, commit_sha, manifest_sha256, summary_json, error, created_at, updated_at
                )
                VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
                ON CONFLICT(attempt_id) DO UPDATE SET
                    status=excluded.status,
                    auditor=excluded.auditor,
                    commit_sha=excluded.commit_sha,
                    manifest_sha256=excluded.manifest_sha256,
                    summary_json=excluded.summary_json,
                    error=excluded.error,
                    updated_at=excluded.updated_at
                """,
                (
                    attempt_id,
                    job_key,
                    project,
                    iteration,
                    status,
                    implementer,
                    auditor,
                    worktree_path,
                    commit_sha,
                    manifest_sha256,
                    canonical_json(redact_structure(summary or {})),
                    redact_text(error),
                    now,
                    now,
                ),
            )
            self._conn.commit()

    def list_aeil_attempts(self, job_key: str) -> list[dict[str, Any]]:
        with self._lock:
            rows = self._conn.execute(
                "SELECT * FROM aeil_attempts WHERE job_key=? ORDER BY iteration ASC, created_at ASC",
                (job_key,),
            ).fetchall()
        return [
            {
                "attempt_id": r["attempt_id"],
                "job_key": r["job_key"],
                "project": r["project"],
                "iteration": r["iteration"],
                "status": r["status"],
                "implementer": r["implementer"],
                "auditor": r["auditor"],
                "worktree_path": r["worktree_path"],
                "commit_sha": r["commit_sha"],
                "manifest_sha256": r["manifest_sha256"],
                "summary": json.loads(r["summary_json"] or "{}"),
                "error": r["error"],
                "created_at": r["created_at"],
                "updated_at": r["updated_at"],
            }
            for r in rows
        ]

    def archive_failed_aeil_attempts(self, job_key: str) -> int:
        with self._lock:
            cur = self._conn.execute(
                "UPDATE aeil_attempts SET job_key=job_key || '-archived' WHERE job_key=? AND status != 'verified'",
                (job_key,),
            )
            self._conn.commit()
            return cur.rowcount

    # ---- Heartbeat state ----

    def get_heartbeat_state(self, project: str) -> dict[str, Any]:
        with self._lock:
            row = self._conn.execute("SELECT * FROM heartbeat_state WHERE project=?", (project,)).fetchone()
        if not row:
            return {
                "project": project,
                "enabled": False,
                "active_job_id": "",
                "consecutive_failures": 0,
                "last_blocker": "",
                "last_tick_at": "",
                "checkpoint": {},
            }
        return {
            "project": row["project"],
            "enabled": bool(row["enabled"]),
            "active_job_id": row["active_job_id"],
            "consecutive_failures": int(row["consecutive_failures"]),
            "last_blocker": row["last_blocker"],
            "last_tick_at": row["last_tick_at"],
            "checkpoint": json.loads(row["checkpoint_json"] or "{}"),
        }

    def save_heartbeat_state(self, state: dict[str, Any]) -> None:
        with self._lock:
            self._conn.execute(
                """
                INSERT INTO heartbeat_state(
                    project, enabled, active_job_id, consecutive_failures,
                    last_blocker, last_tick_at, checkpoint_json
                )
                VALUES (?, ?, ?, ?, ?, ?, ?)
                ON CONFLICT(project) DO UPDATE SET
                    enabled=excluded.enabled,
                    active_job_id=excluded.active_job_id,
                    consecutive_failures=excluded.consecutive_failures,
                    last_blocker=excluded.last_blocker,
                    last_tick_at=excluded.last_tick_at,
                    checkpoint_json=excluded.checkpoint_json
                """,
                (
                    state["project"],
                    int(bool(state.get("enabled", False))),
                    state.get("active_job_id", ""),
                    int(state.get("consecutive_failures", 0)),
                    redact_text(state.get("last_blocker", "")),
                    state.get("last_tick_at", utc_now_iso()),
                    canonical_json(redact_structure(state.get("checkpoint", {}))),
                ),
            )
            self._conn.commit()

    # ---- Worktrees ----

    def save_worktree(self, wt: dict[str, Any]) -> None:
        now = utc_now_iso()
        with self._lock:
            self._conn.execute(
                """
                INSERT INTO worktrees(
                    worktree_id, project, branch, path, base_branch, item_id,
                    status, approval_id, diff_summary, check_evidence_json, created_at, updated_at
                )
                VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
                ON CONFLICT(worktree_id) DO UPDATE SET
                    status=excluded.status,
                    approval_id=excluded.approval_id,
                    diff_summary=excluded.diff_summary,
                    check_evidence_json=excluded.check_evidence_json,
                    updated_at=excluded.updated_at
                """,
                (
                    wt["worktree_id"],
                    wt["project"],
                    wt["branch"],
                    wt["path"],
                    wt["base_branch"],
                    wt.get("item_id", ""),
                    wt["status"],
                    wt.get("approval_id", ""),
                    bound_text(redact_text(wt.get("diff_summary", "")), 2000),
                    canonical_json(redact_structure(wt.get("check_evidence", {}), max_str_chars=2000)),
                    wt.get("created_at", now),
                    now,
                ),
            )
            self._conn.commit()

    def get_worktree(self, worktree_id: str) -> dict[str, Any] | None:
        with self._lock:
            row = self._conn.execute("SELECT * FROM worktrees WHERE worktree_id=?", (worktree_id,)).fetchone()
        if not row:
            return None
        return {
            "worktree_id": row["worktree_id"],
            "project": row["project"],
            "branch": row["branch"],
            "path": row["path"],
            "base_branch": row["base_branch"],
            "item_id": row["item_id"],
            "status": row["status"],
            "approval_id": row["approval_id"],
            "diff_summary": row["diff_summary"],
            "check_evidence": json.loads(row["check_evidence_json"] or "{}"),
            "created_at": row["created_at"],
            "updated_at": row["updated_at"],
        }

    def list_worktrees(self, project: str | None = None) -> list[dict[str, Any]]:
        with self._lock:
            if project:
                rows = self._conn.execute(
                    "SELECT * FROM worktrees WHERE project=? ORDER BY created_at DESC",
                    (project,),
                ).fetchall()
            else:
                rows = self._conn.execute("SELECT * FROM worktrees ORDER BY created_at DESC").fetchall()
        return [
            {
                "worktree_id": r["worktree_id"],
                "project": r["project"],
                "branch": r["branch"],
                "path": r["path"],
                "base_branch": r["base_branch"],
                "item_id": r["item_id"],
                "status": r["status"],
                "approval_id": r["approval_id"],
                "diff_summary": r["diff_summary"],
                "check_evidence": json.loads(r["check_evidence_json"] or "{}"),
                "created_at": r["created_at"],
                "updated_at": r["updated_at"],
            }
            for r in rows
        ]
