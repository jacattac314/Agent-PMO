"""Hermes's own acceptance check for `assurance/run_reasons.py`. The implementing agent may not edit this file."""

import os
import sys
import tempfile
import unittest
from datetime import datetime, timedelta, timezone
from pathlib import Path

sys.path.insert(0, os.getcwd())
from assurance.run_ledger import record_run  # noqa: E402
from assurance.run_reasons import reasons  # noqa: E402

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
        return [tuple(pair) for pair in reasons(self.path, **{"workstream": "hermes", "now": NOW, **change})]

    def test_reasons_are_counted_once_per_run_and_sorted(self):
        link = "https://github.com/o/r/commit/abc"
        self.add(1, evidence=f"{link}; no independent approval; no result for check tests")
        self.add(2, evidence=f"{link}; no independent approval; no independent approval")
        self.add(3, "failed", "commit abc123; task 42; check did not pass: tests")
        self.add(4, "verified", "secret of success")
        self.add(5, evidence="other", workstream="exodus")
        self.assertEqual(self.ask(), [("no independent approval", 2), ("check did not pass: tests", 1), ("no result for check tests", 1)])

    def test_a_reason_that_mentions_a_commit_is_kept(self):
        self.add(1, evidence="no commit by Bot on work")
        self.add(2, evidence="commit none; task 42; failed: tests")
        self.assertEqual(self.ask(), [("failed: tests", 1), ("no commit by Bot on work", 1)])

    def test_ties_are_alphabetical(self):
        for hours_ago, reason in enumerate("adbec", 1):
            self.add(hours_ago, evidence=reason)
        self.assertEqual([r for r, _ in self.ask()], list("abcde"))

    def test_no_run_disappears(self):
        self.add(1)
        self.add(2, "failed", " ; https://example.com/a ; commit none; task 42;")
        self.assertEqual(self.ask(), [("no reason recorded", 2)])

    def test_window_edges(self):
        for hours_ago in (0, 23.99, 24, -1):
            self.add(hours_ago, evidence="late")
        self.assertEqual(self.ask(), [("late", 2)])
        self.assertEqual(self.ask(window_hours=25), [("late", 3)])
        self.assertEqual(self.ask(now=NOW.astimezone(CENTRAL)), [("late", 2)])
        self.assertEqual(self.ask(workstream="quiet"), [])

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
        for bad in ({"workstream": ""}, {"now": "2026-12-22T23:00:00"}, {"window_hours": 0}, {"window_hours": -1}):
            with self.assertRaises(ValueError, msg=str(bad)):
                self.ask(**bad)


if __name__ == "__main__":
    unittest.main()
