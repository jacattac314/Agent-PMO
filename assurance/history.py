"""Durable, idempotent hourly assurance history."""
import sqlite3
from datetime import datetime, timezone

def record(path, hour, passed):
    parsed = datetime.strptime(hour, "%Y-%m-%dT%H:00Z").replace(tzinfo=timezone.utc)
    if parsed.strftime("%Y-%m-%dT%H:00Z") != hour or type(passed) is not bool:
        raise ValueError("canonical UTC hour and boolean required")
    with sqlite3.connect(path) as db:
        db.execute("CREATE TABLE IF NOT EXISTS runs(hour TEXT PRIMARY KEY, passed INTEGER NOT NULL)")
        db.execute("BEGIN IMMEDIATE")
        db.execute("INSERT OR IGNORE INTO runs VALUES (?,?)", (hour, int(passed)))
        rows = db.execute("SELECT passed FROM runs ORDER BY hour DESC").fetchall()
        count = 0
        for (ok,) in rows:
            if ok:
                break
            count += 1
        return count, count >= 2
