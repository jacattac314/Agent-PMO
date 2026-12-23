"""Durable observation ledger. PASS is supplied only by an external evidence verifier."""
import sqlite3
from contextlib import closing
from datetime import datetime, timedelta, timezone

EPOCH = datetime(1970, 1, 1, tzinfo=timezone.utc)
SECOND = 1_000_000  # ts is stored in microseconds
DAY = 86400 * SECOND
SCHEMA = 1

class RunHistory:
    def __init__(self, path):
        self.path = path
        with closing(self.connect()) as db, db:
            db.execute('BEGIN IMMEDIATE')
            db.execute('CREATE TABLE IF NOT EXISTS runs (id TEXT PRIMARY KEY, ts INTEGER NOT NULL, passed INTEGER NOT NULL CHECK(passed IN (0,1)), evidence TEXT NOT NULL)')
            # Version 0 files stored whole seconds.
            version = db.execute('PRAGMA user_version').fetchone()[0]
            if version > SCHEMA:
                raise ValueError('ledger file is from a newer version')
            if version < SCHEMA:
                db.execute('UPDATE runs SET ts=ts*?', (SECOND,))
                db.execute(f'PRAGMA user_version={SCHEMA}')

    def connect(self):
        return sqlite3.connect(self.path, timeout=30)

    @staticmethod
    def timestamp(value):
        if not isinstance(value, datetime) or value.utcoffset() is None:
            raise ValueError('timezone-aware datetime required')
        return (value - EPOCH) // timedelta(microseconds=1)

    def record(self, run_id, at, passed, evidence):
        if not isinstance(run_id, str) or not run_id.strip() or type(passed) is not bool or not isinstance(evidence, str) or not evidence.strip():
            raise ValueError('invalid run observation')
        row = (run_id, self.timestamp(at), int(passed), evidence)
        with closing(self.connect()) as db, db:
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
        with closing(self.connect()) as db, db:
            rows = db.execute('SELECT passed FROM runs WHERE ts<=? ORDER BY ts DESC,rowid DESC', (end,)).fetchall()
            total, passes = db.execute('SELECT COUNT(*), COALESCE(SUM(passed),0) FROM runs WHERE ts>? AND ts<=?', (end-DAY,end)).fetchone()
        streak = 0
        for (passed,) in rows:
            if passed:
                break
            streak += 1
        return dict(total=total, passes=passes, rate=passes/total if total else None, consecutive_incomplete=streak, escalate=streak>=2)
