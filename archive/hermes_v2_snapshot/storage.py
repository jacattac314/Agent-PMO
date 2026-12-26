"""Durable SQLite (WAL) persistence for Hermes conversations, messages, async runs, and worktree proposals."""
from __future__ import annotations

import json
import os
import re
import sqlite3
import threading
import time
import uuid
from contextlib import contextmanager
from pathlib import Path
from typing import Any, Iterator

from events import EVENT_BUS
from protocol import normalize_history_row, now_iso

DEFAULT_STATE_DIR = Path.home() / ".overseer" / "tri-chat"
DEFAULT_CONVERSATION_ID = "default"
_INIT_LOCK = threading.Lock()
_INITIALIZED_DBS: set[str] = set()


def get_history_file() -> Path:
    override = os.environ.get("HERMES_HISTORY_FILE")
    if override:
        return Path(override).expanduser()
    return DEFAULT_STATE_DIR / "history.jsonl"


def get_db_path() -> Path:
    override = os.environ.get("HERMES_DB_PATH")
    if override:
        return Path(override).expanduser()
    hf = get_history_file()
    if os.environ.get("HERMES_HISTORY_FILE"):
        # Keep test isolation automatic whenever HERMES_HISTORY_FILE is overridden
        return hf.with_suffix(".sqlite3")
    return hf.parent / "hermes.sqlite3"


def _connect(db_path: Path) -> sqlite3.Connection:
    db_path.parent.mkdir(parents=True, exist_ok=True)
    conn = sqlite3.connect(str(db_path), timeout=15.0, isolation_level=None)
    conn.row_factory = sqlite3.Row
    conn.execute("PRAGMA journal_mode=WAL")
    conn.execute("PRAGMA synchronous=NORMAL")
    conn.execute("PRAGMA foreign_keys=ON")
    conn.execute("PRAGMA busy_timeout=5000")
    return conn


def _extract_message_fts_body(record: dict[str, Any]) -> str:
    content = record.get("content") if isinstance(record.get("content"), dict) else {}
    parts = [
        str(content.get("summary") or ""),
        str(content.get("body_markdown") or ""),
        str(record.get("text") or ""),
    ]
    return " ".join(p.strip() for p in parts if p and p.strip())[:8000]


def _fts_query_expr(raw_query: str) -> str:
    tokens = re.findall(r"[A-Za-z0-9_]+", raw_query or "")
    if not tokens:
        return ""
    return " ".join(f'"{t}"*' for t in tokens[:10])


def search_records(
    query: str,
    *,
    project_id: str | None = None,
    limit: int = 20,
    checklist_store: dict[str, list[dict[str, Any]]] | None = None,
) -> dict[str, Any]:
    """Search message transcripts and checklist items using SQLite FTS5."""
    expr = _fts_query_expr(query)
    capped = max(1, min(int(limit), 100))
    if not expr:
        return {"query": query, "messages": [], "checklists": []}

    with db_conn() as conn:
        if checklist_store is not None:
            conn.execute("DELETE FROM checklist_fts")
            for proj_key, items in checklist_store.items():
                for item in items or []:
                    conn.execute(
                        """
                        INSERT INTO checklist_fts (item_id, project_key, status, agent, title, last_result)
                        VALUES (?, ?, ?, ?, ?, ?)
                        """,
                        (
                            str(item.get("id") or ""),
                            str(proj_key),
                            str(item.get("status") or ""),
                            str(item.get("agent") or ""),
                            str(item.get("title") or ""),
                            str(item.get("last_result") or "")[:1000],
                        ),
                    )

        msg_sql = """
            SELECT f.msg_id, f.conversation_id, f.project_id, f.sender,
                   snippet(messages_fts, 4, '[', ']', '…', 18) AS snippet,
                   m.created_at
            FROM messages_fts f
            JOIN messages m ON m.id = f.msg_id
            WHERE messages_fts MATCH ?
        """
        msg_params: list[Any] = [expr]
        if project_id:
            msg_sql += " AND (f.project_id = ? OR f.project_id LIKE ?)"
            msg_params.extend([project_id, f"%/{project_id}"])
        msg_sql += " ORDER BY bm25(messages_fts) LIMIT ?"
        msg_params.append(capped)
        msg_rows = conn.execute(msg_sql, msg_params).fetchall()

        cl_sql = """
            SELECT item_id, project_key, status, agent, title,
                   snippet(checklist_fts, 5, '[', ']', '…', 16) AS result_snippet
            FROM checklist_fts
            WHERE checklist_fts MATCH ?
        """
        cl_params: list[Any] = [expr]
        if project_id:
            cl_sql += " AND (project_key = ? OR project_key LIKE ?)"
            cl_params.extend([project_id, f"%/{project_id}"])
        cl_sql += " ORDER BY bm25(checklist_fts) LIMIT ?"
        cl_params.append(capped)
        cl_rows = conn.execute(cl_sql, cl_params).fetchall()

    return {
        "query": query,
        "messages": [dict(r) for r in msg_rows],
        "checklists": [dict(r) for r in cl_rows],
    }


def _ensure_schema(conn: sqlite3.Connection) -> None:
    conn.executescript(
        """
        CREATE TABLE IF NOT EXISTS meta (
            key TEXT PRIMARY KEY,
            value TEXT NOT NULL
        );

        CREATE TABLE IF NOT EXISTS conversations (
            id TEXT PRIMARY KEY,
            title TEXT NOT NULL,
            project_path TEXT,
            created_at TEXT NOT NULL,
            updated_at TEXT NOT NULL,
            archived INTEGER NOT NULL DEFAULT 0
        );

        CREATE TABLE IF NOT EXISTS messages (
            seq INTEGER PRIMARY KEY AUTOINCREMENT,
            id TEXT NOT NULL UNIQUE,
            conversation_id TEXT NOT NULL,
            project_id TEXT,
            sender TEXT NOT NULL,
            message_type TEXT NOT NULL,
            payload_json TEXT NOT NULL,
            created_at TEXT NOT NULL,
            FOREIGN KEY(conversation_id) REFERENCES conversations(id) ON DELETE CASCADE
        );
        CREATE INDEX IF NOT EXISTS idx_messages_conv_seq ON messages(conversation_id, seq);

        CREATE TABLE IF NOT EXISTS runs (
            id TEXT PRIMARY KEY,
            conversation_id TEXT NOT NULL,
            message TEXT NOT NULL,
            project TEXT,
            status TEXT NOT NULL,
            milestone TEXT NOT NULL,
            milestones_json TEXT NOT NULL,
            result_json TEXT,
            error TEXT,
            started_at REAL NOT NULL,
            finished_at REAL,
            updated_at REAL NOT NULL
        );
        CREATE INDEX IF NOT EXISTS idx_runs_started ON runs(started_at DESC);

        CREATE TABLE IF NOT EXISTS proposals (
            id TEXT PRIMARY KEY,
            conversation_id TEXT NOT NULL,
            project_name TEXT NOT NULL,
            project_path TEXT NOT NULL,
            branch_name TEXT NOT NULL,
            worktree_path TEXT NOT NULL,
            base_commit TEXT NOT NULL,
            summary TEXT NOT NULL,
            diff_stat TEXT NOT NULL,
            diff_preview TEXT NOT NULL,
            changed_files_json TEXT NOT NULL,
            status TEXT NOT NULL,
            merge_commit TEXT,
            created_at TEXT NOT NULL,
            resolved_at TEXT
        );
        CREATE INDEX IF NOT EXISTS idx_proposals_status ON proposals(status, created_at DESC);

        CREATE TABLE IF NOT EXISTS heartbeat_projects (
            project_key TEXT PRIMARY KEY,
            project_name TEXT NOT NULL,
            enabled INTEGER NOT NULL DEFAULT 0,
            interval_seconds INTEGER NOT NULL DEFAULT 3600,
            max_run_seconds INTEGER NOT NULL DEFAULT 300,
            max_retries INTEGER NOT NULL DEFAULT 2,
            last_tick_at REAL,
            last_run_id TEXT,
            updated_at TEXT NOT NULL
        );

        CREATE TABLE IF NOT EXISTS heartbeat_backlog (
            id TEXT PRIMARY KEY,
            project_key TEXT NOT NULL,
            project_name TEXT NOT NULL,
            title TEXT NOT NULL,
            acceptance_criteria TEXT NOT NULL,
            assigned_agent TEXT NOT NULL DEFAULT 'auto',
            reviewer_agent TEXT,
            priority INTEGER NOT NULL DEFAULT 100,
            requires_review INTEGER NOT NULL DEFAULT 0,
            approved INTEGER NOT NULL DEFAULT 0,
            approved_by TEXT,
            safe INTEGER NOT NULL DEFAULT 1,
            reversible INTEGER NOT NULL DEFAULT 1,
            repeatable INTEGER NOT NULL DEFAULT 1,
            action_kind TEXT NOT NULL DEFAULT 'implement',
            allowed_paths_json TEXT NOT NULL DEFAULT '[]',
            dependencies_json TEXT NOT NULL DEFAULT '[]',
            status TEXT NOT NULL DEFAULT 'pending',
            checklist_item_id TEXT,
            last_run_id TEXT,
            retry_count INTEGER NOT NULL DEFAULT 0,
            checkpoints_json TEXT NOT NULL DEFAULT '[]',
            outcome_unknown INTEGER NOT NULL DEFAULT 0,
            blocker_signature TEXT,
            blocker_reason TEXT,
            next_step TEXT,
            evidence_json TEXT NOT NULL DEFAULT '[]',
            created_at TEXT NOT NULL,
            updated_at TEXT NOT NULL
        );
        CREATE INDEX IF NOT EXISTS idx_hb_backlog_proj ON heartbeat_backlog(project_key, status, priority, created_at);

        CREATE TABLE IF NOT EXISTS heartbeat_runs (
            run_id TEXT PRIMARY KEY,
            project_key TEXT NOT NULL,
            project_name TEXT NOT NULL,
            tick_bucket INTEGER NOT NULL,
            task_id TEXT,
            checklist_item_id TEXT,
            assigned_agent TEXT,
            reviewer_agent TEXT,
            retry_count INTEGER NOT NULL DEFAULT 0,
            checkpoints_json TEXT NOT NULL DEFAULT '[]',
            last_heartbeat_at REAL,
            outcome_unknown INTEGER NOT NULL DEFAULT 0,
            status TEXT NOT NULL,
            summary TEXT NOT NULL DEFAULT '',
            blocker_reason TEXT,
            next_step TEXT,
            evidence_json TEXT NOT NULL DEFAULT '[]',
            plan_saved_at REAL,
            started_at REAL NOT NULL,
            finished_at REAL,
            updated_at REAL NOT NULL
        );
        CREATE INDEX IF NOT EXISTS idx_hb_runs_proj ON heartbeat_runs(project_key, started_at DESC);
        CREATE INDEX IF NOT EXISTS idx_hb_runs_status ON heartbeat_runs(project_key, status);

        CREATE TABLE IF NOT EXISTS heartbeat_approvals (
            id TEXT PRIMARY KEY,
            project_key TEXT NOT NULL,
            project_name TEXT NOT NULL,
            task_id TEXT NOT NULL,
            run_id TEXT,
            checklist_item_id TEXT,
            action_summary TEXT NOT NULL,
            risk_reason TEXT NOT NULL,
            status TEXT NOT NULL DEFAULT 'pending',
            decided_by TEXT,
            created_at TEXT NOT NULL,
            decided_at TEXT
        );
        CREATE INDEX IF NOT EXISTS idx_hb_approvals_proj ON heartbeat_approvals(project_key, status, created_at DESC);

        CREATE TABLE IF NOT EXISTS heartbeat_notifications (
            dedupe_key TEXT PRIMARY KEY,
            project_key TEXT NOT NULL,
            run_id TEXT,
            kind TEXT NOT NULL,
            message TEXT NOT NULL,
            sent_at REAL NOT NULL
        );

        CREATE TABLE IF NOT EXISTS approval_queue (
            id TEXT PRIMARY KEY,
            conversation_id TEXT NOT NULL,
            project_path TEXT,
            category TEXT NOT NULL,
            risk_reason TEXT NOT NULL,
            summary TEXT NOT NULL,
            operation_type TEXT NOT NULL,
            payload_json TEXT NOT NULL,
            status TEXT NOT NULL DEFAULT 'pending',
            decision_note TEXT,
            result_json TEXT,
            created_at TEXT NOT NULL,
            resolved_at TEXT
        );
        CREATE INDEX IF NOT EXISTS idx_approval_queue_status ON approval_queue(status, created_at DESC);
        CREATE INDEX IF NOT EXISTS idx_approval_queue_conv ON approval_queue(conversation_id, created_at DESC);

        CREATE VIRTUAL TABLE IF NOT EXISTS messages_fts USING fts5(
            msg_id UNINDEXED,
            conversation_id UNINDEXED,
            project_id UNINDEXED,
            sender,
            body,
            tokenize='unicode61'
        );

        CREATE VIRTUAL TABLE IF NOT EXISTS checklist_fts USING fts5(
            item_id UNINDEXED,
            project_key UNINDEXED,
            status UNINDEXED,
            agent UNINDEXED,
            title,
            last_result,
            tokenize='unicode61'
        );

        CREATE TABLE IF NOT EXISTS steering_comments (
            id TEXT PRIMARY KEY,
            project_name TEXT NOT NULL,
            proposal_id TEXT,
            task_id TEXT,
            x_pct REAL,
            y_pct REAL,
            selector TEXT,
            comment TEXT NOT NULL,
            status TEXT NOT NULL DEFAULT 'pending',
            created_at TEXT NOT NULL,
            resolved_at TEXT
        );
        CREATE INDEX IF NOT EXISTS idx_steering_proj ON steering_comments(project_name, status, created_at DESC);

        CREATE TABLE IF NOT EXISTS checklist_items (
            id TEXT NOT NULL,
            project_path TEXT NOT NULL,
            position INTEGER NOT NULL DEFAULT 0,
            payload_json TEXT NOT NULL,
            updated_at TEXT NOT NULL,
            PRIMARY KEY (project_path, id)
        );
        CREATE INDEX IF NOT EXISTS idx_checklist_proj ON checklist_items(project_path, position);

        CREATE TABLE IF NOT EXISTS goal_runs (
            run_id TEXT PRIMARY KEY,
            goal_id TEXT NOT NULL,
            project TEXT NOT NULL,
            goal TEXT NOT NULL,
            status TEXT NOT NULL,
            result_json TEXT,
            error TEXT,
            created_at TEXT NOT NULL,
            updated_at TEXT NOT NULL
        );

        CREATE TABLE IF NOT EXISTS goal_run_events (
            seq INTEGER PRIMARY KEY AUTOINCREMENT,
            run_id TEXT NOT NULL,
            ev_id INTEGER NOT NULL,
            t REAL NOT NULL,
            event TEXT NOT NULL,
            data_json TEXT NOT NULL
        );
        CREATE INDEX IF NOT EXISTS idx_goal_run_events_run ON goal_run_events(run_id, seq);
        """
    )
    ts = now_iso()
    # Idempotent column upgrades for existing DBs
    for tbl, col, ddl in [
        ("heartbeat_backlog", "reviewer_agent", "TEXT"),
        ("heartbeat_backlog", "priority", "INTEGER NOT NULL DEFAULT 100"),
        ("heartbeat_backlog", "requires_review", "INTEGER NOT NULL DEFAULT 0"),
        ("heartbeat_backlog", "checkpoints_json", "TEXT NOT NULL DEFAULT '[]'"),
        ("heartbeat_backlog", "outcome_unknown", "INTEGER NOT NULL DEFAULT 0"),
        ("heartbeat_runs", "reviewer_agent", "TEXT"),
        ("heartbeat_runs", "retry_count", "INTEGER NOT NULL DEFAULT 0"),
        ("heartbeat_runs", "checkpoints_json", "TEXT NOT NULL DEFAULT '[]'"),
        ("heartbeat_runs", "last_heartbeat_at", "REAL"),
        ("heartbeat_runs", "outcome_unknown", "INTEGER NOT NULL DEFAULT 0"),
    ]:
        cols = {r["name"] for r in conn.execute(f"PRAGMA table_info({tbl})").fetchall()}
        if col not in cols:
            conn.execute(f"ALTER TABLE {tbl} ADD COLUMN {col} {ddl}")
    conn.execute(
        """
        INSERT OR IGNORE INTO conversations (id, title, project_path, created_at, updated_at, archived)
        VALUES (?, ?, NULL, ?, ?, 0)
        """,
        (DEFAULT_CONVERSATION_ID, "General", ts, ts),
    )
    # Backfill FTS5 for any existing messages not yet indexed
    missing_rows = conn.execute(
        """
        SELECT m.id, m.conversation_id, m.project_id, m.sender, m.payload_json
        FROM messages m
        WHERE m.id NOT IN (SELECT msg_id FROM messages_fts)
        """
    ).fetchall()
    for row in missing_rows:
        try:
            payload = json.loads(row["payload_json"])
        except Exception:
            payload = {}
        body = _extract_message_fts_body(payload)
        if body:
            conn.execute(
                "INSERT INTO messages_fts (msg_id, conversation_id, project_id, sender, body) VALUES (?, ?, ?, ?, ?)",
                (row["id"], row["conversation_id"], row["project_id"] or "", row["sender"], body),
            )


def _maybe_import_legacy_jsonl(conn: sqlite3.Connection) -> None:
    """Import legacy history.jsonl rows once (and re-check if a legacy file is newly created in tests)."""
    hf = get_history_file()
    if not hf.is_file():
        return
    try:
        st = hf.stat()
        sig = f"{hf.resolve()}:{st.st_size}:{st.st_mtime_ns}"
    except OSError:
        return
    row = conn.execute("SELECT value FROM meta WHERE key = 'imported_jsonl_sig'").fetchone()
    if row and row["value"] == sig:
        return

    existing_count = conn.execute(
        "SELECT COUNT(*) AS c FROM messages WHERE conversation_id = ?",
        (DEFAULT_CONVERSATION_ID,),
    ).fetchone()["c"]
    # Only auto-import when default conversation has no messages yet (prevents overwriting after clear)
    if existing_count == 0:
        lines = hf.read_text(encoding="utf-8", errors="ignore").splitlines()
        conn.execute("BEGIN")
        try:
            for line in lines:
                line = line.strip()
                if not line:
                    continue
                try:
                    raw = json.loads(line)
                    rec = normalize_history_row(raw)
                except Exception:  # noqa: BLE001
                    continue
                conv_id = str(rec.get("conversation_id") or DEFAULT_CONVERSATION_ID)
                ts = str(rec.get("created_at") or now_iso())
                conn.execute(
                    """
                    INSERT OR IGNORE INTO conversations (id, title, project_path, created_at, updated_at, archived)
                    VALUES (?, ?, ?, ?, ?, 0)
                    """,
                    (conv_id, "General" if conv_id == DEFAULT_CONVERSATION_ID else conv_id, rec.get("project_id"), ts, ts),
                )
                conn.execute(
                    """
                    INSERT OR IGNORE INTO messages (id, conversation_id, project_id, sender, message_type, payload_json, created_at)
                    VALUES (?, ?, ?, ?, ?, ?, ?)
                    """,
                    (
                        str(rec.get("id") or f"msg_{uuid.uuid4().hex[:12]}"),
                        conv_id,
                        rec.get("project_id"),
                        str(rec.get("sender") or rec.get("role") or "hermes"),
                        str(rec.get("message_type") or "response"),
                        json.dumps(rec),
                        ts,
                    ),
                )
            conn.execute(
                "INSERT OR REPLACE INTO meta (key, value) VALUES ('imported_jsonl_sig', ?)",
                (sig,),
            )
            conn.execute("COMMIT")
        except Exception:
            conn.execute("ROLLBACK")
            raise
    else:
        conn.execute(
            "INSERT OR REPLACE INTO meta (key, value) VALUES ('imported_jsonl_sig', ?)",
            (sig,),
        )


@contextmanager
def db_conn(*, import_legacy: bool = True) -> Iterator[sqlite3.Connection]:
    db_path = get_db_path()
    key = str(db_path.resolve())
    conn = _connect(db_path)
    try:
        with _INIT_LOCK:
            if key not in _INITIALIZED_DBS or not db_path.exists():
                _ensure_schema(conn)
                _INITIALIZED_DBS.add(key)
        if import_legacy:
            _maybe_import_legacy_jsonl(conn)
        yield conn
    finally:
        conn.close()


def ensure_conversation(
    conversation_id: str | None = None,
    *,
    title: str | None = None,
    project_path: str | None = None,
) -> dict[str, Any]:
    cid = (conversation_id or DEFAULT_CONVERSATION_ID).strip() or DEFAULT_CONVERSATION_ID
    ts = now_iso()
    with db_conn() as conn:
        row = conn.execute("SELECT * FROM conversations WHERE id = ?", (cid,)).fetchone()
        if row:
            return dict(row)
        clean_title = (title or ("General" if cid == DEFAULT_CONVERSATION_ID else "New chat")).strip()[:80] or "New chat"
        conn.execute(
            """
            INSERT INTO conversations (id, title, project_path, created_at, updated_at, archived)
            VALUES (?, ?, ?, ?, ?, 0)
            """,
            (cid, clean_title, project_path, ts, ts),
        )
        return {
            "id": cid,
            "title": clean_title,
            "project_path": project_path,
            "created_at": ts,
            "updated_at": ts,
            "archived": 0,
        }


def create_conversation(title: str | None = None, project_path: str | None = None) -> dict[str, Any]:
    cid = f"conv_{uuid.uuid4().hex[:10]}"
    conv = ensure_conversation(cid, title=title or "New chat", project_path=project_path)
    EVENT_BUS.publish("conversation_changed", {"action": "created", "conversation": conv})
    return conv


def list_conversations(limit: int = 50) -> list[dict[str, Any]]:
    with db_conn() as conn:
        rows = conn.execute(
            """
            SELECT
                c.id,
                c.title,
                c.project_path,
                c.created_at,
                c.updated_at,
                COUNT(m.seq) AS message_count,
                (
                    SELECT m2.payload_json FROM messages m2
                    WHERE m2.conversation_id = c.id
                    ORDER BY m2.seq DESC LIMIT 1
                ) AS last_payload
            FROM conversations c
            LEFT JOIN messages m ON m.conversation_id = c.id
            WHERE c.archived = 0
            GROUP BY c.id
            ORDER BY CASE WHEN c.id = 'default' THEN 0 ELSE 1 END, c.updated_at DESC
            LIMIT ?
            """,
            (max(1, min(limit, 200)),),
        ).fetchall()
        out: list[dict[str, Any]] = []
        for r in rows:
            preview = ""
            if r["last_payload"]:
                try:
                    p = json.loads(r["last_payload"])
                    preview = str(p.get("text") or (p.get("content") or {}).get("summary") or "")[:90]
                except Exception:  # noqa: BLE001
                    preview = ""
            out.append(
                {
                    "id": r["id"],
                    "title": r["title"],
                    "project_path": r["project_path"],
                    "created_at": r["created_at"],
                    "updated_at": r["updated_at"],
                    "message_count": int(r["message_count"] or 0),
                    "preview": preview,
                }
            )
        return out


def rename_conversation(conversation_id: str, title: str, project_path: str | None = None) -> dict[str, Any]:
    clean = title.strip()[:80]
    if not clean:
        raise ValueError("Conversation title cannot be empty.")
    ts = now_iso()
    with db_conn() as conn:
        row = conn.execute("SELECT * FROM conversations WHERE id = ?", (conversation_id,)).fetchone()
        if not row:
            raise KeyError(f"Conversation not found: {conversation_id}")
        if project_path is not None:
            conn.execute(
                "UPDATE conversations SET title = ?, project_path = ?, updated_at = ? WHERE id = ?",
                (clean, project_path or None, ts, conversation_id),
            )
        else:
            conn.execute(
                "UPDATE conversations SET title = ?, updated_at = ? WHERE id = ?",
                (clean, ts, conversation_id),
            )
        updated = conn.execute("SELECT * FROM conversations WHERE id = ?", (conversation_id,)).fetchone()
        conv = dict(updated)
        EVENT_BUS.publish("conversation_changed", {"action": "renamed", "conversation": conv})
        return conv


def delete_conversation(conversation_id: str) -> dict[str, Any]:
    with db_conn() as conn:
        if conversation_id == DEFAULT_CONVERSATION_ID:
            conn.execute("DELETE FROM messages WHERE conversation_id = ?", (DEFAULT_CONVERSATION_ID,))
            conn.execute(
                "UPDATE conversations SET updated_at = ? WHERE id = ?",
                (now_iso(), DEFAULT_CONVERSATION_ID),
            )
            EVENT_BUS.publish("history_cleared", {"conversation_id": DEFAULT_CONVERSATION_ID})
            return {"ok": True, "id": DEFAULT_CONVERSATION_ID, "cleared": True}
        cur = conn.execute("DELETE FROM conversations WHERE id = ?", (conversation_id,))
        if cur.rowcount == 0:
            raise KeyError(f"Conversation not found: {conversation_id}")
        EVENT_BUS.publish("conversation_changed", {"action": "deleted", "conversation_id": conversation_id})
        return {"ok": True, "id": conversation_id, "deleted": True}


def load_messages(conversation_id: str = DEFAULT_CONVERSATION_ID, limit: int = 100) -> list[dict[str, Any]]:
    cid = (conversation_id or DEFAULT_CONVERSATION_ID).strip() or DEFAULT_CONVERSATION_ID
    with db_conn() as conn:
        rows = conn.execute(
            """
            SELECT payload_json FROM (
                SELECT seq, payload_json FROM messages
                WHERE conversation_id = ?
                ORDER BY seq DESC
                LIMIT ?
            ) sub
            ORDER BY seq ASC
            """,
            (cid, max(1, min(limit, 500))),
        ).fetchall()
        out: list[dict[str, Any]] = []
        for r in rows:
            try:
                out.append(normalize_history_row(json.loads(r["payload_json"])))
            except Exception:  # noqa: BLE001
                continue
        return out


def append_message_record(record: dict[str, Any]) -> dict[str, Any]:
    cid = str(record.get("conversation_id") or DEFAULT_CONVERSATION_ID)
    ensure_conversation(cid, project_path=record.get("project_id"))
    msg_id = str(record.get("id") or f"msg_{uuid.uuid4().hex[:12]}")
    record["id"] = msg_id
    record["conversation_id"] = cid
    ts = str(record.get("created_at") or now_iso())
    with db_conn() as conn:
        conn.execute("BEGIN")
        try:
            conn.execute(
                """
                INSERT OR REPLACE INTO messages (id, conversation_id, project_id, sender, message_type, payload_json, created_at)
                VALUES (?, ?, ?, ?, ?, ?, ?)
                """,
                (
                    msg_id,
                    cid,
                    record.get("project_id"),
                    str(record.get("sender") or record.get("role") or "hermes"),
                    str(record.get("message_type") or "response"),
                    json.dumps(record),
                    ts,
                ),
            )
            # Auto-title new threads from the first user prompt
            if cid != DEFAULT_CONVERSATION_ID and record.get("sender") == "user":
                conv = conn.execute("SELECT title FROM conversations WHERE id = ?", (cid,)).fetchone()
                if conv and conv["title"] in ("New chat", "Untitled"):
                    summary = str((record.get("content") or {}).get("summary") or record.get("text") or "").strip()
                    if summary:
                        auto_title = summary.splitlines()[0][:44].strip()
                        conn.execute("UPDATE conversations SET title = ? WHERE id = ?", (auto_title, cid))
            conn.execute("DELETE FROM messages_fts WHERE msg_id = ?", (msg_id,))
            fts_body = _extract_message_fts_body(record)
            if fts_body:
                conn.execute(
                    "INSERT INTO messages_fts (msg_id, conversation_id, project_id, sender, body) VALUES (?, ?, ?, ?, ?)",
                    (msg_id, cid, str(record.get("project_id") or ""), str(record.get("sender") or record.get("role") or "hermes"), fts_body),
                )
            conn.execute("UPDATE conversations SET updated_at = ? WHERE id = ?", (ts, cid))
            conn.execute("COMMIT")
        except Exception:
            conn.execute("ROLLBACK")
            raise
    EVENT_BUS.publish("message_created", {"conversation_id": cid, "message": record})
    return record


def upsert_project_card_record(
    project_id: str,
    record: dict[str, Any],
    *,
    conversation_id: str = DEFAULT_CONVERSATION_ID,
) -> dict[str, Any]:
    cid = (conversation_id or DEFAULT_CONVERSATION_ID).strip() or DEFAULT_CONVERSATION_ID
    ensure_conversation(cid, project_path=project_id)
    with db_conn() as conn:
        existing = conn.execute(
            """
            SELECT seq, id, created_at FROM messages
            WHERE conversation_id = ? AND message_type = 'project_card' AND project_id = ?
            ORDER BY seq DESC LIMIT 1
            """,
            (cid, project_id),
        ).fetchone()
        if existing:
            record["id"] = existing["id"]
            record["created_at"] = existing["created_at"]
            record["ts"] = existing["created_at"]
            record["conversation_id"] = cid
            conn.execute(
                "UPDATE messages SET payload_json = ? WHERE seq = ?",
                (json.dumps(record), existing["seq"]),
            )
            conn.execute("UPDATE conversations SET updated_at = ? WHERE id = ?", (now_iso(), cid))
            EVENT_BUS.publish("message_updated", {"conversation_id": cid, "message": record})
            return record
    record["conversation_id"] = cid
    return append_message_record(record)


def clear_messages(conversation_id: str = DEFAULT_CONVERSATION_ID) -> None:
    cid = (conversation_id or DEFAULT_CONVERSATION_ID).strip() or DEFAULT_CONVERSATION_ID
    with db_conn(import_legacy=False) as conn:
        conn.execute("DELETE FROM messages WHERE conversation_id = ?", (cid,))
        conn.execute("UPDATE conversations SET updated_at = ? WHERE id = ?", (now_iso(), cid))
        # Record current legacy JSONL signature so clearing doesn't re-import stale lines
        hf = get_history_file()
        if cid == DEFAULT_CONVERSATION_ID and hf.is_file():
            try:
                hf.unlink()
            except OSError:
                pass
            conn.execute("DELETE FROM meta WHERE key = 'imported_jsonl_sig'")
    EVENT_BUS.publish("history_cleared", {"conversation_id": cid})


# --- Durable Async Runs ---

def create_run_record(
    run_id: str,
    *,
    conversation_id: str,
    message: str,
    project: str | None,
    started_at: float,
    milestone: str = "Starting…",
) -> dict[str, Any]:
    ensure_conversation(conversation_id, project_path=project)
    milestones = [{"stage": milestone, "elapsed_s": 0.0}]
    with db_conn() as conn:
        conn.execute(
            """
            INSERT INTO runs (id, conversation_id, message, project, status, milestone, milestones_json, result_json, error, started_at, finished_at, updated_at)
            VALUES (?, ?, ?, ?, 'running', ?, ?, NULL, NULL, ?, NULL, ?)
            """,
            (run_id, conversation_id, message[:2000], project, milestone, json.dumps(milestones), started_at, started_at),
        )
    return get_run_record(run_id) or {}


def update_run_record(
    run_id: str,
    *,
    status: str | None = None,
    milestone: str | None = None,
    milestones: list[dict[str, Any]] | None = None,
    result: dict[str, Any] | None = None,
    error: str | None = None,
    finished_at: float | None = None,
) -> None:
    now_t = time.time()
    fields: list[str] = ["updated_at = ?"]
    vals: list[Any] = [now_t]
    if status is not None:
        fields.append("status = ?")
        vals.append(status)
    if milestone is not None:
        fields.append("milestone = ?")
        vals.append(milestone)
    if milestones is not None:
        fields.append("milestones_json = ?")
        vals.append(json.dumps(milestones))
    if result is not None:
        fields.append("result_json = ?")
        vals.append(json.dumps(result))
    if error is not None:
        fields.append("error = ?")
        vals.append(error[:1000])
    if finished_at is not None:
        fields.append("finished_at = ?")
        vals.append(finished_at)
    vals.append(run_id)
    with db_conn() as conn:
        conn.execute(f"UPDATE runs SET {', '.join(fields)} WHERE id = ?", vals)


def get_run_record(run_id: str) -> dict[str, Any] | None:
    with db_conn() as conn:
        row = conn.execute("SELECT * FROM runs WHERE id = ?", (run_id,)).fetchone()
        if not row:
            return None
        started = float(row["started_at"])
        finished = float(row["finished_at"]) if row["finished_at"] is not None else None
        elapsed = round((finished or time.time()) - started, 2)
        return {
            "run_id": row["id"],
            "conversation_id": row["conversation_id"],
            "status": row["status"],
            "elapsed_s": elapsed,
            "milestone": row["milestone"],
            "milestones": json.loads(row["milestones_json"] or "[]"),
            "result": json.loads(row["result_json"]) if row["result_json"] else None,
            "error": row["error"],
            "started_at": started,
            "finished_at": finished,
        }


def recover_interrupted_runs() -> int:
    """Mark any leftover 'running' runs from a previous process crash/restart as 'interrupted'."""
    now_t = time.time()
    with db_conn() as conn:
        cur = conn.execute(
            """
            UPDATE runs
            SET status = 'interrupted',
                milestone = 'Interrupted by service restart',
                error = 'Hermes restarted while this run was executing. You can safely retry.',
                finished_at = ?,
                updated_at = ?
            WHERE status = 'running'
            """,
            (now_t, now_t),
        )
        conn.execute(
            """
            UPDATE goal_runs
            SET status = 'interrupted',
                error = 'Hermes restarted while this goal run was executing.',
                updated_at = ?
            WHERE status = 'running'
            """,
            (now_iso(),),
        )
        return int(cur.rowcount or 0)


def list_run_records(
    *,
    status: str | None = None,
    conversation_id: str | None = None,
    limit: int = 20,
) -> list[dict[str, Any]]:
    clauses: list[str] = []
    params: list[Any] = []
    if status:
        clauses.append("status = ?")
        params.append(status)
    if conversation_id:
        clauses.append("conversation_id = ?")
        params.append(conversation_id)
    where = f"WHERE {' AND '.join(clauses)}" if clauses else ""
    params.append(max(1, min(limit, 100)))
    with db_conn() as conn:
        rows = conn.execute(
            f"SELECT * FROM runs {where} ORDER BY started_at DESC LIMIT ?",
            params,
        ).fetchall()
        out: list[dict[str, Any]] = []
        for row in rows:
            started = float(row["started_at"])
            finished = float(row["finished_at"]) if row["finished_at"] is not None else None
            elapsed = round((finished or time.time()) - started, 2)
            out.append(
                {
                    "run_id": row["id"],
                    "conversation_id": row["conversation_id"],
                    "message": row["message"],
                    "project": row["project"],
                    "status": row["status"],
                    "elapsed_s": elapsed,
                    "milestone": row["milestone"],
                    "milestones": json.loads(row["milestones_json"] or "[]"),
                    "result": json.loads(row["result_json"]) if row["result_json"] else None,
                    "error": row["error"],
                    "started_at": started,
                    "finished_at": finished,
                }
            )
        return out


# --- Centralized Approval Queue ---

def _row_to_approval(row: sqlite3.Row) -> dict[str, Any]:
    return {
        "id": row["id"],
        "conversation_id": row["conversation_id"],
        "project_path": row["project_path"],
        "category": row["category"],
        "risk_reason": row["risk_reason"],
        "summary": row["summary"],
        "operation_type": row["operation_type"],
        "payload": json.loads(row["payload_json"] or "{}"),
        "status": row["status"],
        "decision_note": row["decision_note"],
        "result": json.loads(row["result_json"]) if row["result_json"] else None,
        "created_at": row["created_at"],
        "resolved_at": row["resolved_at"],
    }


def create_approval_record(
    *,
    conversation_id: str,
    project_path: str | None,
    category: str,
    risk_reason: str,
    summary: str,
    operation_type: str,
    payload: dict[str, Any],
    approval_id: str | None = None,
) -> dict[str, Any]:
    cid = (conversation_id or DEFAULT_CONVERSATION_ID).strip() or DEFAULT_CONVERSATION_ID
    ensure_conversation(cid, project_path=project_path)
    aid = approval_id or f"appr_{uuid.uuid4().hex[:12]}"
    ts = now_iso()
    with db_conn() as conn:
        conn.execute(
            """
            INSERT INTO approval_queue (
                id, conversation_id, project_path, category, risk_reason, summary,
                operation_type, payload_json, status, decision_note, result_json,
                created_at, resolved_at
            ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, 'pending', NULL, NULL, ?, NULL)
            """,
            (
                aid,
                cid,
                project_path,
                category[:40],
                risk_reason[:300],
                summary[:400],
                operation_type[:40],
                json.dumps(payload),
                ts,
            ),
        )
    rec = get_approval_record(aid) or {}
    EVENT_BUS.publish("approval_changed", {"action": "created", "approval": rec})
    return rec


def get_approval_record(approval_id: str) -> dict[str, Any] | None:
    with db_conn() as conn:
        row = conn.execute("SELECT * FROM approval_queue WHERE id = ?", (approval_id,)).fetchone()
        return _row_to_approval(row) if row else None


def list_approval_records(
    *,
    status: str | None = None,
    conversation_id: str | None = None,
    limit: int = 50,
) -> list[dict[str, Any]]:
    clauses: list[str] = []
    params: list[Any] = []
    if status:
        clauses.append("status = ?")
        params.append(status)
    if conversation_id:
        clauses.append("conversation_id = ?")
        params.append(conversation_id)
    where = f"WHERE {' AND '.join(clauses)}" if clauses else ""
    params.append(max(1, min(limit, 200)))
    with db_conn() as conn:
        rows = conn.execute(
            f"SELECT * FROM approval_queue {where} ORDER BY created_at DESC LIMIT ?",
            params,
        ).fetchall()
        return [_row_to_approval(r) for r in rows]


def resolve_approval_record(
    approval_id: str,
    status: str,
    *,
    decision_note: str | None = None,
    result: dict[str, Any] | None = None,
    expected_current: str | None = None,
) -> dict[str, Any]:
    ts = now_iso()
    with db_conn() as conn:
        row = conn.execute("SELECT * FROM approval_queue WHERE id = ?", (approval_id,)).fetchone()
        if not row:
            raise KeyError(f"Approval not found: {approval_id}")
        if expected_current and row["status"] != expected_current:
            raise ValueError(f"Approval {approval_id} is already {row['status']}.")
        conn.execute(
            """
            UPDATE approval_queue
            SET status = ?, decision_note = COALESCE(?, decision_note),
                result_json = COALESCE(?, result_json), resolved_at = ?
            WHERE id = ?
            """,
            (
                status,
                decision_note[:400] if decision_note is not None else None,
                json.dumps(result) if result is not None else None,
                ts,
                approval_id,
            ),
        )
    rec = get_approval_record(approval_id) or {}
    EVENT_BUS.publish("approval_changed", {"action": status, "approval": rec})
    return rec


# --- Worktree Proposals ---

def create_proposal_record(
    *,
    proposal_id: str,
    conversation_id: str,
    project_name: str,
    project_path: str,
    branch_name: str,
    worktree_path: str,
    base_commit: str,
    summary: str,
    diff_stat: str,
    diff_preview: str,
    changed_files: list[str],
) -> dict[str, Any]:
    ts = now_iso()
    with db_conn() as conn:
        conn.execute(
            """
            INSERT INTO proposals (
                id, conversation_id, project_name, project_path, branch_name, worktree_path,
                base_commit, summary, diff_stat, diff_preview, changed_files_json,
                status, merge_commit, created_at, resolved_at
            ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, 'pending', NULL, ?, NULL)
            """,
            (
                proposal_id,
                conversation_id,
                project_name,
                project_path,
                branch_name,
                worktree_path,
                base_commit,
                summary[:400],
                diff_stat[:2000],
                diff_preview[:12000],
                json.dumps(changed_files[:100]),
                ts,
            ),
        )
    return get_proposal_record(proposal_id) or {}


def _row_to_proposal(row: sqlite3.Row) -> dict[str, Any]:
    return {
        "id": row["id"],
        "conversation_id": row["conversation_id"],
        "project_name": row["project_name"],
        "project_path": row["project_path"],
        "branch_name": row["branch_name"],
        "worktree_path": row["worktree_path"],
        "base_commit": row["base_commit"],
        "summary": row["summary"],
        "diff_stat": row["diff_stat"],
        "diff_preview": row["diff_preview"],
        "changed_files": json.loads(row["changed_files_json"] or "[]"),
        "status": row["status"],
        "merge_commit": row["merge_commit"],
        "created_at": row["created_at"],
        "resolved_at": row["resolved_at"],
    }


def get_proposal_record(proposal_id: str) -> dict[str, Any] | None:
    with db_conn() as conn:
        row = conn.execute("SELECT * FROM proposals WHERE id = ?", (proposal_id,)).fetchone()
        return _row_to_proposal(row) if row else None


def list_proposal_records(status: str | None = None, limit: int = 30) -> list[dict[str, Any]]:
    with db_conn() as conn:
        if status:
            rows = conn.execute(
                "SELECT * FROM proposals WHERE status = ? ORDER BY created_at DESC LIMIT ?",
                (status, max(1, min(limit, 100))),
            ).fetchall()
        else:
            rows = conn.execute(
                "SELECT * FROM proposals ORDER BY created_at DESC LIMIT ?",
                (max(1, min(limit, 100))),
            ).fetchall()
        return [_row_to_proposal(r) for r in rows]


def update_proposal_status(
    proposal_id: str,
    status: str,
    *,
    merge_commit: str | None = None,
) -> dict[str, Any]:
    ts = now_iso()
    with db_conn() as conn:
        conn.execute(
            "UPDATE proposals SET status = ?, merge_commit = COALESCE(?, merge_commit), resolved_at = ? WHERE id = ?",
            (status, merge_commit, ts, proposal_id),
        )
        row = conn.execute("SELECT * FROM proposals WHERE id = ?", (proposal_id,)).fetchone()
        if not row:
            raise KeyError(f"Proposal not found: {proposal_id}")
        return _row_to_proposal(row)


# --- Hermes Agent Heartbeat Persistence ---

def _row_to_hb_project(row: sqlite3.Row) -> dict[str, Any]:
    return {
        "project_key": row["project_key"],
        "project_name": row["project_name"],
        "enabled": bool(row["enabled"]),
        "interval_seconds": int(row["interval_seconds"]),
        "max_run_seconds": int(row["max_run_seconds"]),
        "max_retries": int(row["max_retries"]),
        "last_tick_at": float(row["last_tick_at"]) if row["last_tick_at"] is not None else None,
        "last_run_id": row["last_run_id"],
        "updated_at": row["updated_at"],
    }


def get_heartbeat_project(project_key: str) -> dict[str, Any] | None:
    with db_conn(import_legacy=False) as conn:
        row = conn.execute("SELECT * FROM heartbeat_projects WHERE project_key = ?", (project_key,)).fetchone()
        return _row_to_hb_project(row) if row else None


def list_heartbeat_projects(*, enabled_only: bool = False) -> list[dict[str, Any]]:
    with db_conn(import_legacy=False) as conn:
        if enabled_only:
            rows = conn.execute(
                "SELECT * FROM heartbeat_projects WHERE enabled = 1 ORDER BY project_name ASC"
            ).fetchall()
        else:
            rows = conn.execute("SELECT * FROM heartbeat_projects ORDER BY project_name ASC").fetchall()
        return [_row_to_hb_project(r) for r in rows]


def upsert_heartbeat_project(
    project_key: str,
    project_name: str,
    *,
    enabled: bool | None = None,
    interval_seconds: int | None = None,
    max_run_seconds: int | None = None,
    max_retries: int | None = None,
    last_tick_at: float | None = None,
    last_run_id: str | None = None,
) -> dict[str, Any]:
    ts = now_iso()
    with db_conn(import_legacy=False) as conn:
        existing = conn.execute("SELECT * FROM heartbeat_projects WHERE project_key = ?", (project_key,)).fetchone()
        if existing is None:
            conn.execute(
                """
                INSERT INTO heartbeat_projects (
                    project_key, project_name, enabled, interval_seconds, max_run_seconds,
                    max_retries, last_tick_at, last_run_id, updated_at
                ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?)
                """,
                (
                    project_key,
                    project_name,
                    1 if enabled else 0,
                    int(interval_seconds if interval_seconds is not None else 3600),
                    int(max_run_seconds if max_run_seconds is not None else 300),
                    int(max_retries if max_retries is not None else 2),
                    last_tick_at,
                    last_run_id,
                    ts,
                ),
            )
        else:
            fields = ["project_name = ?", "updated_at = ?"]
            vals: list[Any] = [project_name, ts]
            if enabled is not None:
                fields.append("enabled = ?")
                vals.append(1 if enabled else 0)
            if interval_seconds is not None:
                fields.append("interval_seconds = ?")
                vals.append(int(interval_seconds))
            if max_run_seconds is not None:
                fields.append("max_run_seconds = ?")
                vals.append(int(max_run_seconds))
            if max_retries is not None:
                fields.append("max_retries = ?")
                vals.append(int(max_retries))
            if last_tick_at is not None:
                fields.append("last_tick_at = ?")
                vals.append(float(last_tick_at))
            if last_run_id is not None:
                fields.append("last_run_id = ?")
                vals.append(last_run_id)
            vals.append(project_key)
            conn.execute(f"UPDATE heartbeat_projects SET {', '.join(fields)} WHERE project_key = ?", vals)
        row = conn.execute("SELECT * FROM heartbeat_projects WHERE project_key = ?", (project_key,)).fetchone()
        return _row_to_hb_project(row)


def _row_to_hb_backlog(row: sqlite3.Row) -> dict[str, Any]:
    return {
        "id": row["id"],
        "project_key": row["project_key"],
        "project_name": row["project_name"],
        "title": row["title"],
        "acceptance_criteria": row["acceptance_criteria"],
        "assigned_agent": row["assigned_agent"],
        "reviewer_agent": row["reviewer_agent"],
        "priority": int(row["priority"] if row["priority"] is not None else 100),
        "requires_review": bool(row["requires_review"]),
        "approved": bool(row["approved"]),
        "approved_by": row["approved_by"],
        "safe": bool(row["safe"]),
        "reversible": bool(row["reversible"]),
        "repeatable": bool(row["repeatable"]),
        "action_kind": row["action_kind"],
        "allowed_paths": json.loads(row["allowed_paths_json"] or "[]"),
        "dependencies": json.loads(row["dependencies_json"] or "[]"),
        "status": row["status"],
        "checklist_item_id": row["checklist_item_id"],
        "last_run_id": row["last_run_id"],
        "retry_count": int(row["retry_count"] or 0),
        "checkpoints": json.loads(row["checkpoints_json"] or "[]"),
        "outcome_unknown": bool(row["outcome_unknown"]),
        "blocker_signature": row["blocker_signature"],
        "blocker_reason": row["blocker_reason"],
        "next_step": row["next_step"],
        "evidence": json.loads(row["evidence_json"] or "[]"),
        "created_at": row["created_at"],
        "updated_at": row["updated_at"],
    }


def upsert_heartbeat_backlog_item(
    *,
    item_id: str,
    project_key: str,
    project_name: str,
    title: str,
    acceptance_criteria: str,
    assigned_agent: str = "auto",
    reviewer_agent: str | None = None,
    priority: int = 100,
    requires_review: bool = False,
    approved: bool = True,
    approved_by: str = "operator",
    safe: bool = True,
    reversible: bool = True,
    repeatable: bool = True,
    action_kind: str = "implement",
    allowed_paths: list[str] | None = None,
    dependencies: list[str] | None = None,
    preserve_existing_state: bool = False,
) -> dict[str, Any]:
    ts = now_iso()
    with db_conn(import_legacy=False) as conn:
        existing = conn.execute("SELECT * FROM heartbeat_backlog WHERE id = ?", (item_id,)).fetchone()
        if existing and preserve_existing_state:
            return _row_to_hb_backlog(existing)
        if existing:
            conn.execute(
                """
                UPDATE heartbeat_backlog
                SET title = ?, acceptance_criteria = ?, assigned_agent = ?, reviewer_agent = ?,
                    priority = ?, requires_review = ?, approved = ?, approved_by = ?,
                    safe = ?, reversible = ?, repeatable = ?, action_kind = ?,
                    allowed_paths_json = ?, dependencies_json = ?, updated_at = ?
                WHERE id = ?
                """,
                (
                    title[:400],
                    acceptance_criteria[:600],
                    assigned_agent,
                    reviewer_agent,
                    int(priority),
                    1 if requires_review else 0,
                    1 if approved else 0,
                    approved_by,
                    1 if safe else 0,
                    1 if reversible else 0,
                    1 if repeatable else 0,
                    action_kind,
                    json.dumps(allowed_paths or []),
                    json.dumps(dependencies or []),
                    ts,
                    item_id,
                ),
            )
        else:
            conn.execute(
                """
                INSERT INTO heartbeat_backlog (
                    id, project_key, project_name, title, acceptance_criteria, assigned_agent,
                    reviewer_agent, priority, requires_review, approved, approved_by, safe,
                    reversible, repeatable, action_kind, allowed_paths_json, dependencies_json,
                    status, created_at, updated_at
                ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, 'pending', ?, ?)
                """,
                (
                    item_id,
                    project_key,
                    project_name,
                    title[:400],
                    acceptance_criteria[:600],
                    assigned_agent,
                    reviewer_agent,
                    int(priority),
                    1 if requires_review else 0,
                    1 if approved else 0,
                    approved_by,
                    1 if safe else 0,
                    1 if reversible else 0,
                    1 if repeatable else 0,
                    action_kind,
                    json.dumps(allowed_paths or []),
                    json.dumps(dependencies or []),
                    ts,
                    ts,
                ),
            )
        row = conn.execute("SELECT * FROM heartbeat_backlog WHERE id = ?", (item_id,)).fetchone()
        return _row_to_hb_backlog(row)


def list_heartbeat_backlog(project_key: str) -> list[dict[str, Any]]:
    with db_conn(import_legacy=False) as conn:
        rows = conn.execute(
            "SELECT * FROM heartbeat_backlog WHERE project_key = ? ORDER BY priority ASC, rowid ASC",
            (project_key,),
        ).fetchall()
        return [_row_to_hb_backlog(r) for r in rows]


def get_heartbeat_backlog_item(item_id: str) -> dict[str, Any] | None:
    with db_conn(import_legacy=False) as conn:
        row = conn.execute("SELECT * FROM heartbeat_backlog WHERE id = ?", (item_id,)).fetchone()
        return _row_to_hb_backlog(row) if row else None


def update_heartbeat_backlog_item(
    item_id: str,
    *,
    status: str | None = None,
    assigned_agent: str | None = None,
    reviewer_agent: str | None = None,
    checklist_item_id: str | None = None,
    last_run_id: str | None = None,
    retry_count: int | None = None,
    checkpoints: list[dict[str, Any]] | None = None,
    outcome_unknown: bool | None = None,
    blocker_signature: str | None = None,
    blocker_reason: str | None = None,
    next_step: str | None = None,
    evidence: list[dict[str, Any]] | None = None,
    clear_blocker: bool = False,
) -> dict[str, Any]:
    ts = now_iso()
    fields = ["updated_at = ?"]
    vals: list[Any] = [ts]
    if status is not None:
        fields.append("status = ?")
        vals.append(status)
    if assigned_agent is not None:
        fields.append("assigned_agent = ?")
        vals.append(assigned_agent)
    if reviewer_agent is not None:
        fields.append("reviewer_agent = ?")
        vals.append(reviewer_agent)
    if checklist_item_id is not None:
        fields.append("checklist_item_id = ?")
        vals.append(checklist_item_id)
    if last_run_id is not None:
        fields.append("last_run_id = ?")
        vals.append(last_run_id)
    if retry_count is not None:
        fields.append("retry_count = ?")
        vals.append(int(retry_count))
    if checkpoints is not None:
        fields.append("checkpoints_json = ?")
        vals.append(json.dumps(checkpoints[-20:]))
    if outcome_unknown is not None:
        fields.append("outcome_unknown = ?")
        vals.append(1 if outcome_unknown else 0)
    if clear_blocker:
        fields.append("blocker_signature = NULL")
        fields.append("blocker_reason = NULL")
    else:
        if blocker_signature is not None:
            fields.append("blocker_signature = ?")
            vals.append(blocker_signature)
        if blocker_reason is not None:
            fields.append("blocker_reason = ?")
            vals.append(blocker_reason[:500])
    if next_step is not None:
        fields.append("next_step = ?")
        vals.append(next_step[:300])
    if evidence is not None:
        fields.append("evidence_json = ?")
        vals.append(json.dumps(evidence[-20:]))
    vals.append(item_id)
    with db_conn(import_legacy=False) as conn:
        conn.execute(f"UPDATE heartbeat_backlog SET {', '.join(fields)} WHERE id = ?", vals)
        row = conn.execute("SELECT * FROM heartbeat_backlog WHERE id = ?", (item_id,)).fetchone()
        if not row:
            raise KeyError(f"Heartbeat backlog item not found: {item_id}")
        return _row_to_hb_backlog(row)


def _row_to_hb_run(row: sqlite3.Row) -> dict[str, Any]:
    return {
        "run_id": row["run_id"],
        "project_key": row["project_key"],
        "project_name": row["project_name"],
        "tick_bucket": int(row["tick_bucket"]),
        "task_id": row["task_id"],
        "checklist_item_id": row["checklist_item_id"],
        "assigned_agent": row["assigned_agent"],
        "reviewer_agent": row["reviewer_agent"],
        "retry_count": int(row["retry_count"] or 0),
        "checkpoints": json.loads(row["checkpoints_json"] or "[]"),
        "last_heartbeat_at": float(row["last_heartbeat_at"]) if row["last_heartbeat_at"] is not None else float(row["started_at"]),
        "outcome_unknown": bool(row["outcome_unknown"]),
        "status": row["status"],
        "summary": row["summary"],
        "blocker_reason": row["blocker_reason"],
        "next_step": row["next_step"],
        "evidence": json.loads(row["evidence_json"] or "[]"),
        "plan_saved_at": float(row["plan_saved_at"]) if row["plan_saved_at"] is not None else None,
        "started_at": float(row["started_at"]),
        "finished_at": float(row["finished_at"]) if row["finished_at"] is not None else None,
        "updated_at": float(row["updated_at"]),
    }


def try_start_heartbeat_run(
    *,
    run_id: str,
    project_key: str,
    project_name: str,
    tick_bucket: int,
    started_at: float,
    max_global_executing: int = 1,
) -> tuple[bool, dict[str, Any]]:
    """Atomically acquire active run slot (enforces per-project non-overlap AND pilot global task limit)."""
    with db_conn(import_legacy=False) as conn:
        conn.execute("BEGIN IMMEDIATE")
        try:
            active_proj = conn.execute(
                "SELECT * FROM heartbeat_runs WHERE project_key = ? AND status = 'running' ORDER BY started_at DESC LIMIT 1",
                (project_key,),
            ).fetchone()
            if active_proj is not None:
                conn.execute("COMMIT")
                return False, _row_to_hb_run(active_proj)
            active_global = conn.execute(
                "SELECT * FROM heartbeat_runs WHERE status = 'running' ORDER BY started_at DESC",
            ).fetchall()
            if len(active_global) >= max(1, int(max_global_executing)):
                conn.execute("COMMIT")
                return False, _row_to_hb_run(active_global[0])
            conn.execute(
                """
                INSERT INTO heartbeat_runs (
                    run_id, project_key, project_name, tick_bucket, status,
                    last_heartbeat_at, started_at, updated_at
                ) VALUES (?, ?, ?, ?, 'running', ?, ?, ?)
                """,
                (run_id, project_key, project_name, int(tick_bucket), float(started_at), float(started_at), float(started_at)),
            )
            conn.execute("COMMIT")
            row = conn.execute("SELECT * FROM heartbeat_runs WHERE run_id = ?", (run_id,)).fetchone()
            return True, _row_to_hb_run(row)
        except Exception:
            conn.execute("ROLLBACK")
            raise


def update_heartbeat_run(
    run_id: str,
    *,
    task_id: str | None = None,
    checklist_item_id: str | None = None,
    assigned_agent: str | None = None,
    reviewer_agent: str | None = None,
    retry_count: int | None = None,
    checkpoints: list[dict[str, Any]] | None = None,
    last_heartbeat_at: float | None = None,
    outcome_unknown: bool | None = None,
    status: str | None = None,
    summary: str | None = None,
    blocker_reason: str | None = None,
    next_step: str | None = None,
    evidence: list[dict[str, Any]] | None = None,
    plan_saved_at: float | None = None,
    finished_at: float | None = None,
    updated_at: float | None = None,
) -> dict[str, Any]:
    now_t = float(updated_at if updated_at is not None else time.time())
    fields = ["updated_at = ?"]
    vals: list[Any] = [now_t]
    if task_id is not None:
        fields.append("task_id = ?")
        vals.append(task_id)
    if checklist_item_id is not None:
        fields.append("checklist_item_id = ?")
        vals.append(checklist_item_id)
    if assigned_agent is not None:
        fields.append("assigned_agent = ?")
        vals.append(assigned_agent)
    if reviewer_agent is not None:
        fields.append("reviewer_agent = ?")
        vals.append(reviewer_agent)
    if retry_count is not None:
        fields.append("retry_count = ?")
        vals.append(int(retry_count))
    if checkpoints is not None:
        fields.append("checkpoints_json = ?")
        vals.append(json.dumps(checkpoints[-20:]))
    if last_heartbeat_at is not None:
        fields.append("last_heartbeat_at = ?")
        vals.append(float(last_heartbeat_at))
    if outcome_unknown is not None:
        fields.append("outcome_unknown = ?")
        vals.append(1 if outcome_unknown else 0)
    if status is not None:
        fields.append("status = ?")
        vals.append(status)
    if summary is not None:
        fields.append("summary = ?")
        vals.append(summary[:1000])
    if blocker_reason is not None:
        fields.append("blocker_reason = ?")
        vals.append(blocker_reason[:500])
    if next_step is not None:
        fields.append("next_step = ?")
        vals.append(next_step[:300])
    if evidence is not None:
        fields.append("evidence_json = ?")
        vals.append(json.dumps(evidence[-20:]))
    if plan_saved_at is not None:
        fields.append("plan_saved_at = ?")
        vals.append(float(plan_saved_at))
    if finished_at is not None:
        fields.append("finished_at = ?")
        vals.append(float(finished_at))
    vals.append(run_id)
    with db_conn(import_legacy=False) as conn:
        conn.execute(f"UPDATE heartbeat_runs SET {', '.join(fields)} WHERE run_id = ?", vals)
        row = conn.execute("SELECT * FROM heartbeat_runs WHERE run_id = ?", (run_id,)).fetchone()
        if not row:
            raise KeyError(f"Heartbeat run not found: {run_id}")
        return _row_to_hb_run(row)


def record_heartbeat_checkpoint(
    run_id: str,
    stage: str,
    *,
    ts: float,
    detail: str = "",
    verified: bool = True,
    outcome_unknown: bool | None = None,
) -> dict[str, Any]:
    """Persist a verified checkpoint and refresh liveness heartbeat so long healthy runs survive hourly ticks."""
    with db_conn(import_legacy=False) as conn:
        row = conn.execute("SELECT * FROM heartbeat_runs WHERE run_id = ?", (run_id,)).fetchone()
        if not row:
            raise KeyError(f"Heartbeat run not found: {run_id}")
        cps = json.loads(row["checkpoints_json"] or "[]")
        cp = {"stage": stage, "detail": detail[:240], "verified": bool(verified), "ts": float(ts)}
        cps.append(cp)
        unknown_val = int(bool(outcome_unknown)) if outcome_unknown is not None else int(row["outcome_unknown"] or 0)
        conn.execute(
            """
            UPDATE heartbeat_runs
            SET checkpoints_json = ?, last_heartbeat_at = ?, outcome_unknown = ?, updated_at = ?
            WHERE run_id = ?
            """,
            (json.dumps(cps[-20:]), float(ts), unknown_val, float(ts), run_id),
        )
        if row["task_id"]:
            conn.execute(
                """
                UPDATE heartbeat_backlog
                SET checkpoints_json = ?, outcome_unknown = ?, updated_at = ?
                WHERE id = ?
                """,
                (json.dumps(cps[-20:]), unknown_val, now_iso(), row["task_id"]),
            )
        updated = conn.execute("SELECT * FROM heartbeat_runs WHERE run_id = ?", (run_id,)).fetchone()
        return _row_to_hb_run(updated)


def list_heartbeat_runs(project_key: str | None = None, limit: int = 30) -> list[dict[str, Any]]:
    with db_conn(import_legacy=False) as conn:
        if project_key:
            rows = conn.execute(
                "SELECT * FROM heartbeat_runs WHERE project_key = ? ORDER BY started_at DESC LIMIT ?",
                (project_key, max(1, min(limit, 100))),
            ).fetchall()
        else:
            rows = conn.execute(
                "SELECT * FROM heartbeat_runs ORDER BY started_at DESC LIMIT ?",
                (max(1, min(limit, 100)),),
            ).fetchall()
        return [_row_to_hb_run(r) for r in rows]


def recover_stalled_heartbeat_runs(
    *,
    now_ts: float,
    stall_timeout_seconds: float,
    project_key: str | None = None,
) -> list[dict[str, Any]]:
    """Detect stalled workers and recover safe repeatable tasks from their last verified checkpoint.
    Never blindly replays any task whose action outcome is unknown or non-repeatable."""
    cutoff = float(now_ts) - float(stall_timeout_seconds)
    recovered: list[dict[str, Any]] = []
    with db_conn(import_legacy=False) as conn:
        conn.execute("BEGIN IMMEDIATE")
        try:
            if project_key:
                rows = conn.execute(
                    """
                    SELECT * FROM heartbeat_runs
                    WHERE project_key = ? AND status = 'running' AND COALESCE(last_heartbeat_at, started_at) <= ?
                    """,
                    (project_key, cutoff),
                ).fetchall()
            else:
                rows = conn.execute(
                    """
                    SELECT * FROM heartbeat_runs
                    WHERE status = 'running' AND COALESCE(last_heartbeat_at, started_at) <= ?
                    """,
                    (cutoff,),
                ).fetchall()
            for r in rows:
                task_id = r["task_id"]
                task_row = conn.execute("SELECT * FROM heartbeat_backlog WHERE id = ?", (task_id,)).fetchone() if task_id else None
                unknown = bool(r["outcome_unknown"]) or (bool(task_row["outcome_unknown"]) if task_row else False)
                can_replay = (
                    task_row is not None
                    and bool(task_row["safe"])
                    and bool(task_row["reversible"])
                    and bool(task_row["repeatable"])
                    and not unknown
                )
                if can_replay:
                    conn.execute(
                        """
                        UPDATE heartbeat_runs
                        SET status = 'stalled_recovered',
                            summary = 'Worker stalled; recovered from last verified checkpoint.',
                            finished_at = ?, updated_at = ?
                        WHERE run_id = ?
                        """,
                        (float(now_ts), float(now_ts), r["run_id"]),
                    )
                    conn.execute(
                        """
                        UPDATE heartbeat_backlog
                        SET status = 'pending', next_step = 'Resuming from last verified checkpoint after stall.', updated_at = ?
                        WHERE id = ? AND status = 'in_progress'
                        """,
                        (now_iso(), task_id),
                    )
                    recovered.append({"run_id": r["run_id"], "task_id": task_id, "project_key": r["project_key"], "action": "recovered_checkpoint"})
                else:
                    reason = "Worker stalled with unknown action outcome — manual verification required before replaying."
                    conn.execute(
                        """
                        UPDATE heartbeat_runs
                        SET status = 'blocked',
                            summary = ?, blocker_reason = ?, finished_at = ?, updated_at = ?
                        WHERE run_id = ?
                        """,
                        (reason, reason, float(now_ts), float(now_ts), r["run_id"]),
                    )
                    if task_id:
                        conn.execute(
                            """
                            UPDATE heartbeat_backlog
                            SET status = 'blocked', outcome_unknown = 1, blocker_reason = ?,
                                next_step = 'Verify prior action outcome manually before re-enabling.', updated_at = ?
                            WHERE id = ?
                            """,
                            (reason, now_iso(), task_id),
                        )
                    recovered.append({"run_id": r["run_id"], "task_id": task_id, "project_key": r["project_key"], "action": "blocked_unknown_outcome", "reason": reason})
            conn.execute("COMMIT")
        except Exception:
            conn.execute("ROLLBACK")
            raise
    return recovered


def recover_interrupted_heartbeat_runs(*, now_ts: float | None = None) -> int:
    """Mark leftover 'running' heartbeat runs on startup without blindly replaying unknown outcomes."""
    t = float(now_ts if now_ts is not None else time.time())
    recovered = recover_stalled_heartbeat_runs(now_ts=t, stall_timeout_seconds=-1.0)
    return len(recovered)


def _row_to_hb_approval(row: sqlite3.Row) -> dict[str, Any]:
    return {
        "id": row["id"],
        "project_key": row["project_key"],
        "project_name": row["project_name"],
        "task_id": row["task_id"],
        "run_id": row["run_id"],
        "checklist_item_id": row["checklist_item_id"],
        "action_summary": row["action_summary"],
        "risk_reason": row["risk_reason"],
        "status": row["status"],
        "decided_by": row["decided_by"],
        "created_at": row["created_at"],
        "decided_at": row["decided_at"],
    }


def get_or_create_heartbeat_approval(
    *,
    project_key: str,
    project_name: str,
    task_id: str,
    run_id: str | None,
    checklist_item_id: str | None,
    action_summary: str,
    risk_reason: str,
) -> tuple[bool, dict[str, Any]]:
    """Return (created, approval) without duplicating pending approvals for the same risky task."""
    with db_conn(import_legacy=False) as conn:
        existing = conn.execute(
            """
            SELECT * FROM heartbeat_approvals
            WHERE project_key = ? AND task_id = ? AND status = 'pending'
            ORDER BY created_at DESC LIMIT 1
            """,
            (project_key, task_id),
        ).fetchone()
        if existing:
            return False, _row_to_hb_approval(existing)
        aid = f"hbapp_{uuid.uuid4().hex[:10]}"
        ts = now_iso()
        conn.execute(
            """
            INSERT INTO heartbeat_approvals (
                id, project_key, project_name, task_id, run_id, checklist_item_id,
                action_summary, risk_reason, status, created_at
            ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, 'pending', ?)
            """,
            (aid, project_key, project_name, task_id, run_id, checklist_item_id, action_summary[:400], risk_reason[:300], ts),
        )
        row = conn.execute("SELECT * FROM heartbeat_approvals WHERE id = ?", (aid,)).fetchone()
        return True, _row_to_hb_approval(row)


def list_heartbeat_approvals(project_key: str | None = None, status: str | None = None) -> list[dict[str, Any]]:
    with db_conn(import_legacy=False) as conn:
        clauses: list[str] = []
        vals: list[Any] = []
        if project_key:
            clauses.append("project_key = ?")
            vals.append(project_key)
        if status:
            clauses.append("status = ?")
            vals.append(status)
        where = f"WHERE {' AND '.join(clauses)}" if clauses else ""
        rows = conn.execute(
            f"SELECT * FROM heartbeat_approvals {where} ORDER BY created_at DESC LIMIT 100",
            vals,
        ).fetchall()
        return [_row_to_hb_approval(r) for r in rows]


def has_operator_approval(project_key: str, task_id: str) -> bool:
    """Only explicit operator approval rows in SQLite count as permission — never chat/repo/agent text."""
    with db_conn(import_legacy=False) as conn:
        row = conn.execute(
            """
            SELECT 1 FROM heartbeat_approvals
            WHERE project_key = ? AND task_id = ? AND status = 'approved' AND decided_by = 'operator'
            LIMIT 1
            """,
            (project_key, task_id),
        ).fetchone()
        return row is not None


def decide_heartbeat_approval(approval_id: str, decision: str, *, decided_by: str = "operator") -> dict[str, Any]:
    if decision not in ("approved", "rejected"):
        raise ValueError("Decision must be 'approved' or 'rejected'.")
    ts = now_iso()
    with db_conn(import_legacy=False) as conn:
        row = conn.execute("SELECT * FROM heartbeat_approvals WHERE id = ?", (approval_id,)).fetchone()
        if not row:
            raise KeyError(f"Heartbeat approval not found: {approval_id}")
        if row["status"] != "pending":
            raise ValueError(f"Approval {approval_id} is already {row['status']}.")
        conn.execute(
            "UPDATE heartbeat_approvals SET status = ?, decided_by = ?, decided_at = ? WHERE id = ?",
            (decision, decided_by, ts, approval_id),
        )
        updated = conn.execute("SELECT * FROM heartbeat_approvals WHERE id = ?", (approval_id,)).fetchone()
        return _row_to_hb_approval(updated)


def record_heartbeat_notification_once(
    *,
    dedupe_key: str,
    project_key: str,
    run_id: str | None,
    kind: str,
    message: str,
    sent_at: float,
) -> bool:
    """Return True iff this notification key has never been recorded before (atomic dedupe across restarts)."""
    with db_conn(import_legacy=False) as conn:
        cur = conn.execute(
            """
            INSERT OR IGNORE INTO heartbeat_notifications (dedupe_key, project_key, run_id, kind, message, sent_at)
            VALUES (?, ?, ?, ?, ?, ?)
            """,
            (dedupe_key, project_key, run_id, kind, message[:500], float(sent_at)),
        )
        return int(cur.rowcount or 0) == 1


def list_heartbeat_notifications(project_key: str | None = None) -> list[dict[str, Any]]:
    with db_conn(import_legacy=False) as conn:
        if project_key:
            rows = conn.execute(
                "SELECT * FROM heartbeat_notifications WHERE project_key = ? ORDER BY sent_at DESC LIMIT 100",
                (project_key,),
            ).fetchall()
        else:
            rows = conn.execute(
                "SELECT * FROM heartbeat_notifications ORDER BY sent_at DESC LIMIT 100"
            ).fetchall()
        return [dict(r) for r in rows]


def create_steering_comment(
    *,
    project_name: str,
    comment: str,
    proposal_id: str | None = None,
    task_id: str | None = None,
    x_pct: float | None = None,
    y_pct: float | None = None,
    selector: str | None = None,
) -> dict[str, Any]:
    cid = f"steer_{uuid.uuid4().hex[:10]}"
    ts = now_iso()
    with db_conn(import_legacy=False) as conn:
        conn.execute(
            """
            INSERT INTO steering_comments
            (id, project_name, proposal_id, task_id, x_pct, y_pct, selector, comment, status, created_at)
            VALUES (?, ?, ?, ?, ?, ?, ?, ?, 'pending', ?)
            """,
            (cid, project_name, proposal_id, task_id, x_pct, y_pct, selector, comment, ts),
        )
        row = conn.execute("SELECT * FROM steering_comments WHERE id = ?", (cid,)).fetchone()
        return dict(row)


def list_steering_comments(project_name: str, *, status: str | None = None) -> list[dict[str, Any]]:
    with db_conn(import_legacy=False) as conn:
        if status:
            rows = conn.execute(
                "SELECT * FROM steering_comments WHERE project_name = ? AND status = ? ORDER BY created_at DESC LIMIT 50",
                (project_name, status),
            ).fetchall()
        else:
            rows = conn.execute(
                "SELECT * FROM steering_comments WHERE project_name = ? ORDER BY created_at DESC LIMIT 50",
                (project_name,),
            ).fetchall()
        return [dict(r) for r in rows]


def resolve_steering_comment(comment_id: str) -> dict[str, Any] | None:
    ts = now_iso()
    with db_conn(import_legacy=False) as conn:
        conn.execute(
            "UPDATE steering_comments SET status = 'resolved', resolved_at = ? WHERE id = ?",
            (ts, comment_id),
        )
        row = conn.execute("SELECT * FROM steering_comments WHERE id = ?", (comment_id,)).fetchone()
        return dict(row) if row else None


def read_checklist_store_db() -> dict[str, list[dict[str, Any]]]:
    with db_conn(import_legacy=False) as conn:
        rows = conn.execute(
            "SELECT project_path, payload_json FROM checklist_items ORDER BY project_path, position ASC"
        ).fetchall()
        out: dict[str, list[dict[str, Any]]] = {}
        for r in rows:
            try:
                item = json.loads(r["payload_json"])
            except Exception:
                continue
            out.setdefault(r["project_path"], []).append(item)
        return out


def write_checklist_store_db(data: dict[str, list[dict[str, Any]]]) -> None:
    ts = now_iso()
    with db_conn(import_legacy=False) as conn:
        conn.execute("DELETE FROM checklist_items")
        for proj_path, items in data.items():
            for pos, item in enumerate(items):
                conn.execute(
                    """
                    INSERT INTO checklist_items (id, project_path, position, payload_json, updated_at)
                    VALUES (?, ?, ?, ?, ?)
                    """,
                    (str(item.get("id") or pos), str(proj_path), pos, json.dumps(item, ensure_ascii=False), ts),
                )


def create_goal_run_record(*, run_id: str, goal_id: str, project: str, goal: str, status: str = "running") -> None:
    ts = now_iso()
    with db_conn(import_legacy=False) as conn:
        conn.execute(
            """
            INSERT OR REPLACE INTO goal_runs (run_id, goal_id, project, goal, status, result_json, error, created_at, updated_at)
            VALUES (?, ?, ?, ?, ?, NULL, NULL, ?, ?)
            """,
            (run_id, goal_id, project, goal, status, ts, ts),
        )


def append_goal_run_event(*, run_id: str, ev_id: int, t: float, event: str, data: dict[str, Any]) -> None:
    with db_conn(import_legacy=False) as conn:
        conn.execute(
            "INSERT INTO goal_run_events (run_id, ev_id, t, event, data_json) VALUES (?, ?, ?, ?, ?)",
            (run_id, ev_id, t, event, json.dumps(data or {}, ensure_ascii=False)),
        )


def update_goal_run_record(*, run_id: str, status: str, result: Any = None, error: str | None = None) -> None:
    ts = now_iso()
    with db_conn(import_legacy=False) as conn:
        conn.execute(
            """
            UPDATE goal_runs
            SET status = ?, result_json = ?, error = ?, updated_at = ?
            WHERE run_id = ?
            """,
            (status, json.dumps(result, ensure_ascii=False) if result is not None else None, error, ts, run_id),
        )


def get_goal_run_record(run_id: str) -> dict[str, Any] | None:
    with db_conn(import_legacy=False) as conn:
        row = conn.execute("SELECT * FROM goal_runs WHERE run_id = ?", (run_id,)).fetchone()
        if not row:
            return None
        ev_rows = conn.execute(
            "SELECT ev_id, t, event, data_json FROM goal_run_events WHERE run_id = ? ORDER BY seq ASC",
            (run_id,),
        ).fetchall()
        events = []
        for er in ev_rows:
            try:
                d = json.loads(er["data_json"])
            except Exception:
                d = {}
            events.append({"id": er["ev_id"], "t": er["t"], "event": er["event"], "data": d})
        res = None
        if row["result_json"]:
            try:
                res = json.loads(row["result_json"])
            except Exception:
                res = None
        return {
            "run_id": row["run_id"],
            "goal_id": row["goal_id"],
            "project": row["project"],
            "status": row["status"],
            "events": events,
            "result": res,
            "error": row["error"],
        }
