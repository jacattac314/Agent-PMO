"""Durable, idempotent ledger of delivery runs."""

from __future__ import annotations

import sqlite3
from contextlib import closing
from datetime import datetime, timedelta, timezone
from pathlib import Path

OUTCOMES = ("verified", "failed", "unverified")
ESCALATE_AFTER = 2


def _utc(value: str | datetime) -> datetime:
    """Accept an ISO 8601 string or a datetime, either of which must carry a time zone."""
    if isinstance(value, str):
        # Python 3.10 does not parse a trailing "Z".
        value = datetime.fromisoformat(value[:-1] + "+00:00" if value.endswith("Z") else value)
    if not isinstance(value, datetime) or value.utcoffset() is None:
        raise ValueError("time with a time zone required")
    return value.astimezone(timezone.utc)


def _stamp(value: datetime) -> str:
    # Fixed width, so text order in SQLite is time order.
    return value.isoformat(timespec="microseconds")


def _require_ids(*values: str) -> None:
    if not all(isinstance(value, str) and value.strip() for value in values):
        raise ValueError("non-blank workstream and run_id required")


def _connect(path: str | Path) -> sqlite3.Connection:
    db = sqlite3.connect(str(path), timeout=30)
    db.execute(
        "CREATE TABLE IF NOT EXISTS delivery_runs("
        "workstream TEXT NOT NULL, run_id TEXT NOT NULL, started_at TEXT NOT NULL, "
        "outcome TEXT NOT NULL, evidence TEXT NOT NULL, PRIMARY KEY(workstream, run_id))"
    )
    return db


def record_run(
    path: str | Path,
    *,
    workstream: str,
    run_id: str,
    started_at: str | datetime,
    outcome: str,
    evidence: str = "",
) -> bool:
    """Store a run. True if new, False if an exact replay, ValueError if it conflicts."""
    _require_ids(workstream, run_id)
    if outcome not in OUTCOMES or not isinstance(evidence, str):
        raise ValueError("known outcome and text evidence required")
    if outcome == "verified" and not evidence.strip():
        raise ValueError("a verified run needs evidence")
    details = (_stamp(_utc(started_at)), outcome, evidence)
    # closing() releases the file; the inner "with db" commits or rolls back.
    with closing(_connect(path)) as db, db:
        inserted = db.execute(
            "INSERT OR IGNORE INTO delivery_runs VALUES (?,?,?,?,?)",
            (workstream, run_id, *details),
        ).rowcount
        if inserted:
            return True
        stored = db.execute(
            "SELECT started_at, outcome, evidence FROM delivery_runs WHERE workstream=? AND run_id=?",
            (workstream, run_id),
        ).fetchone()
        if stored != details:
            raise ValueError("run already recorded with different details")
        return False


def summary(
    path: str | Path,
    *,
    workstream: str,
    now: str | datetime,
    window_hours: float = 24,
) -> dict[str, int]:
    """Count the workstream's runs started in the window (now - window_hours, now]."""
    _require_ids(workstream)
    end = _utc(now)
    if not window_hours > 0:
        raise ValueError("positive window_hours required")
    start = end - timedelta(hours=window_hours)
    with closing(_connect(path)) as db, db:
        rows = db.execute(
            "SELECT outcome, COUNT(*) FROM delivery_runs "
            "WHERE workstream=? AND started_at>? AND started_at<=? GROUP BY outcome",
            (workstream, _stamp(start), _stamp(end)),
        ).fetchall()
    counts = dict.fromkeys(OUTCOMES, 0)
    counts.update(rows)
    return {"total": sum(counts.values()), **counts}


def failure_streak(path: str | Path, *, workstream: str, now: str | datetime) -> int:
    """Count the workstream's latest runs, up to now, since its last verified run.

    Failed and unverified runs both count. Runs started at the same moment are taken in the
    order they were recorded.
    """
    _require_ids(workstream)
    end = _stamp(_utc(now))
    streak = 0
    with closing(_connect(path)) as db, db:
        for (outcome,) in db.execute(
            "SELECT outcome FROM delivery_runs WHERE workstream=? AND started_at<=? "
            "ORDER BY started_at DESC, rowid DESC",
            (workstream, end),
        ):
            if outcome == "verified":
                break
            streak += 1
    return streak


def needs_escalation(path: str | Path, *, workstream: str, now: str | datetime) -> bool:
    """True once ESCALATE_AFTER runs in a row have ended without verification."""
    return failure_streak(path, workstream=workstream, now=now) >= ESCALATE_AFTER


def recorded_runs(path: str | Path, *, workstream: str) -> set[str]:
    """The run IDs already stored for the workstream."""
    _require_ids(workstream)
    with closing(_connect(path)) as db, db:
        rows = db.execute("SELECT run_id FROM delivery_runs WHERE workstream=?", (workstream,)).fetchall()
    return {run_id for (run_id,) in rows}
