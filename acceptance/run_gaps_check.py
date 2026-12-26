"""Hermes's own acceptance check for `assurance/run_gaps.py`. The implementing agent may not edit this file."""

import os
import sys
import tempfile
import unittest
from datetime import datetime, timedelta, timezone
from pathlib import Path

sys.path.insert(0, os.getcwd())
from assurance.run_ledger import record_run  # noqa: E402
from assurance.run_gaps import missing_hours  # noqa: E402

NOW = datetime(2026, 12, 22, 23, 0, tzinfo=timezone.utc)
CENTRAL = timezone(timedelta(hours=-6))


class Acceptance(unittest.TestCase):
    def setUp(self):
        folder = tempfile.TemporaryDirectory()
        self.addCleanup(folder.cleanup)
        self.path, self.n = Path(folder.name) / "ledger.sqlite", 0

    def add(self, hours_ago, outcome="unverified", evidence="", workstream="hermes"):
        self.n += 1
        record_run(self.path, workstream=workstream, run_id=f"r{self.n}", started_at=NOW - timedelta(hours=hours_ago),
                   outcome=outcome, evidence=evidence or ("commit abc" if outcome == "verified" else ""))

    def ask(self, **change):
        return missing_hours(self.path, **{"workstream": "hermes", "since": NOW - timedelta(hours=10), "now": NOW, **change})

    def hours_ago(self, **change):
        return [(NOW - t).total_seconds() / 3600 for t in self.ask(**change)]

    def test_any_outcome_covers_its_hour(self):
        for hours_ago, outcome in ((10, "verified"), (8.01, "failed"), (7.5, "unverified")):  # hours starting 10, 9 and 8 ago
            self.add(hours_ago, outcome)
        self.add(7, workstream="exodus")
        self.assertEqual(self.hours_ago(), [7])

    def test_only_whole_settled_hours(self):
        self.add(100)
        self.assertEqual(self.hours_ago(), [10, 9, 8, 7])  # the hour that ended exactly 6 hours ago is included
        self.assertEqual(self.hours_ago(since=NOW - timedelta(hours=9.5)), [9, 8, 7])
        self.assertEqual(self.hours_ago(now=NOW + timedelta(minutes=59)), [10, 9, 8, 7])
        self.assertEqual(self.hours_ago(grace_hours=0), [10, 9, 8, 7, 6, 5, 4, 3, 2, 1])
        self.assertEqual(self.hours_ago(since=NOW), [])

    def test_time_zones(self):
        self.add(9)
        plain = self.ask()
        self.assertEqual(plain, self.ask(since=(NOW - timedelta(hours=10)).astimezone(CENTRAL), now=NOW.astimezone(CENTRAL)))
        self.assertEqual(plain, self.ask(since="2026-12-22T07:00:00-06:00", now="2026-12-22T23:00:00Z"))
        self.assertTrue(all(t.utcoffset() == timedelta(0) for t in plain))

    def test_reading_changes_nothing(self):
        with self.assertRaises(FileNotFoundError):
            self.ask()
        self.assertFalse(self.path.exists())
        self.add(1)
        before = self.path.read_bytes()
        self.ask()
        self.assertEqual(self.path.read_bytes(), before)

    def test_bad_input_is_refused(self):
        self.add(1)
        for bad in ({"workstream": " "}, {"now": "2026-12-22T23:00:00"}, {"since": "2026-12-22T13:00:00"}, {"grace_hours": -1}, {"since": NOW + timedelta(hours=1)}):
            with self.assertRaises(ValueError, msg=str(bad)):
                self.ask(**bad)


if __name__ == "__main__":
    unittest.main()
