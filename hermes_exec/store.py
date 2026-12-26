"""SQLite state: requests, passkeys, sessions and a hash-chained audit log."""
from __future__ import annotations

import hashlib
import json
import os
import secrets
import sqlite3
import threading
import time
from pathlib import Path
from typing import Any

SCHEMA = """
CREATE TABLE IF NOT EXISTS requests (
  id TEXT PRIMARY KEY, envelope TEXT NOT NULL, state TEXT NOT NULL, expires_at INTEGER NOT NULL,
  exit_code INTEGER, output TEXT NOT NULL DEFAULT '', say TEXT NOT NULL DEFAULT '', run_ms REAL);
CREATE TABLE IF NOT EXISTS passkeys (id BLOB PRIMARY KEY, public_key BLOB NOT NULL, sign_count INTEGER NOT NULL);
CREATE TABLE IF NOT EXISTS secrets (hash TEXT PRIMARY KEY, kind TEXT NOT NULL, expires_at REAL NOT NULL);
CREATE TABLE IF NOT EXISTS audit (
  seq INTEGER PRIMARY KEY, ts REAL NOT NULL, event TEXT NOT NULL, request_id TEXT NOT NULL,
  detail TEXT NOT NULL, prev TEXT NOT NULL, hash TEXT NOT NULL);
"""
GENESIS = "0" * 64


def _sha(text: str) -> str:
    return hashlib.sha256(text.encode()).hexdigest()


class Store:
    def __init__(self, path: Path) -> None:
        path.parent.mkdir(parents=True, exist_ok=True, mode=0o700)
        os.close(os.open(path, os.O_CREAT | os.O_RDWR, 0o600))
        self._lock = threading.RLock()
        self._db = sqlite3.connect(path, check_same_thread=False, isolation_level=None)
        self._db.row_factory = sqlite3.Row
        self._db.execute("PRAGMA journal_mode=WAL")
        # "Used" must survive a power cut, or an approval could run twice.
        self._db.execute("PRAGMA synchronous=FULL")
        self._db.executescript(SCHEMA)

    def all(self, sql: str, *args: Any) -> list[sqlite3.Row]:
        with self._lock:
            return self._db.execute(sql, args).fetchall()

    def run(self, sql: str, *args: Any) -> int:
        with self._lock:
            return self._db.execute(sql, args).rowcount

    # Requests

    def add_request(self, envelope: dict[str, Any], canonical: str) -> None:
        self.run(
            "INSERT INTO requests(id, envelope, state, expires_at) VALUES (?,?,'pending',?)",
            envelope["id"], canonical, envelope["expires_at"],
        )
        self.audit("requested", envelope["id"], argv=envelope["argv"], cwd=envelope["cwd"], device=envelope["device"])

    def get_request(self, rid: str) -> sqlite3.Row | None:
        rows = self.all("SELECT * FROM requests WHERE id=?", rid)
        return rows[0] if rows else None

    def move(self, rid: str, old: str, new: str) -> bool:
        """Atomic state change. Only one caller can ever win pending -> running."""
        return self.run("UPDATE requests SET state=? WHERE id=? AND state=?", new, rid, old) == 1

    def finish(self, rid: str, state: str, exit_code: int | None, output: str, say: str, run_ms: float) -> None:
        self.run(
            "UPDATE requests SET state=?, exit_code=?, output=?, say=?, run_ms=? WHERE id=?",
            state, exit_code, output, say, run_ms, rid,
        )

    def expire_old(self) -> None:
        for row in self.all("SELECT id FROM requests WHERE state='pending' AND expires_at<?", time.time()):
            if self.move(row["id"], "pending", "expired"):
                self.audit("expired", row["id"])

    def recover(self) -> None:
        """After a crash the outcome of a running command is unknown. Say so, and never run it again."""
        for row in self.all("SELECT id FROM requests WHERE state='running'"):
            self.finish(row["id"], "unknown", None, "", "Hermes restarted while this was running. Its outcome is unknown.", 0)
            self.audit("outcome_unknown", row["id"])

    # One-time codes, sessions and the Shortcut token: only hashes are stored

    def issue(self, kind: str, ttl_s: float, value: str | None = None) -> str:
        value = value or secrets.token_urlsafe(32)
        self.run("INSERT INTO secrets VALUES (?,?,?)", _sha(f"{kind}:{value}"), kind, time.time() + ttl_s)
        return value

    def check(self, kind: str, value: str) -> bool:
        return bool(self.all("SELECT 1 FROM secrets WHERE hash=? AND expires_at>?", _sha(f"{kind}:{value}"), time.time()))

    def consume(self, kind: str, value: str) -> bool:
        return self.run("DELETE FROM secrets WHERE hash=? AND expires_at>?", _sha(f"{kind}:{value}"), time.time()) == 1

    def revoke(self, kind: str) -> None:
        self.run("DELETE FROM secrets WHERE kind=?", kind)

    # Audit

    def audit(self, event: str, request_id: str = "", **detail: Any) -> None:
        with self._lock:
            last = self._db.execute("SELECT hash FROM audit ORDER BY seq DESC LIMIT 1").fetchone()
            prev, ts, body = last["hash"] if last else GENESIS, time.time(), json.dumps(detail, sort_keys=True)
            row_hash = _sha(f"{prev}|{ts!r}|{event}|{request_id}|{body}")
            self._db.execute(
                "INSERT INTO audit(ts, event, request_id, detail, prev, hash) VALUES (?,?,?,?,?,?)",
                (ts, event, request_id, body, prev, row_hash),
            )

    def audit_intact(self) -> bool:
        prev = GENESIS
        for r in self.all("SELECT * FROM audit ORDER BY seq"):
            if r["prev"] != prev or r["hash"] != _sha(f"{prev}|{r['ts']!r}|{r['event']}|{r['request_id']}|{r['detail']}"):
                return False
            prev = r["hash"]
        return True
