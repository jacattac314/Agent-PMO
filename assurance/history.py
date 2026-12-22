"""Durable, idempotent hourly assurance history."""

from __future__ import annotations

import sqlite3
from datetime import datetime, timedelta, timezone
from pathlib import Path


def record(path: str | Path, hour: str, passed: bool) -> tuple[int, bool]:
    parsed = datetime.strptime(hour, "%Y-%m-%dT%H:00Z").replace(tzinfo=timezone.utc)
    if parsed.strftime("%Y-%m-%dT%H:00Z") != hour or type(passed) is not bool:
        raise ValueError("canonical UTC hour and boolean required")
    with sqlite3.connect(str(path)) as db:
        db.execute("CREATE TABLE IF NOT EXISTS runs(hour TEXT PRIMARY KEY, passed INTEGER NOT NULL)")
        db.execute("BEGIN IMMEDIATE")
        db.execute("INSERT OR IGNORE INTO runs VALUES (?,?)", (hour, int(passed)))
        rows = db.execute("SELECT hour, passed FROM runs ORDER BY hour DESC").fetchall()
        count = 0
        expected = parsed
        for stamp, ok in rows:
            actual = datetime.strptime(stamp, "%Y-%m-%dT%H:00Z").replace(tzinfo=timezone.utc)
            if actual > expected:
                continue
            count += int((expected - actual).total_seconds() // 3600)
            if ok:
                break
            count += 1
            expected = actual - timedelta(hours=1)
        return count, count >= 2
