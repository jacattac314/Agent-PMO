"""Durable observation ledger. PASS is supplied only by an external evidence verifier."""
import sqlite3
from datetime import datetime, timezone

class RunHistory:
    def __init__(self, path):
        self.path = path
        with sqlite3.connect(path) as db:
            db.execute('CREATE TABLE IF NOT EXISTS runs (id TEXT PRIMARY KEY, ts INTEGER NOT NULL, passed INTEGER NOT NULL CHECK(passed IN (0,1)), evidence TEXT NOT NULL)')

    @staticmethod
    def timestamp(value):
        if not isinstance(value, datetime) or value.utcoffset() is None:
            raise ValueError('timezone-aware datetime required')
        return int(value.timestamp())

    def record(self, run_id, at, passed, evidence):
        if not isinstance(run_id, str) or not run_id.strip() or type(passed) is not bool or not isinstance(evidence, str) or not evidence.strip():
            raise ValueError('invalid run observation')
        row = (run_id, self.timestamp(at), int(passed), evidence)
        with sqlite3.connect(self.path) as db:
            db.execute('BEGIN IMMEDIATE')
            old = db.execute('SELECT * FROM runs WHERE id=?', (run_id,)).fetchone()
            if old is not None:
                if old != row:
                    raise ValueError('conflicting duplicate run')
                return False
            db.execute('INSERT INTO runs VALUES (?,?,?,?)', row)
            return True

    def summary(self, now):
        end = self.timestamp(now)
        with sqlite3.connect(self.path) as db:
            rows = db.execute('SELECT passed FROM runs WHERE ts<=? ORDER BY ts DESC,id DESC', (end,)).fetchall()
            total, passes = db.execute('SELECT COUNT(*), COALESCE(SUM(passed),0) FROM runs WHERE ts>? AND ts<=?', (end-86400,end)).fetchone()
        streak = 0
        for (passed,) in rows:
            if passed:
                break
            streak += 1
        return dict(total=total, passes=passes, rate=passes/total if total else None, consecutive_incomplete=streak, escalate=streak>=2)
