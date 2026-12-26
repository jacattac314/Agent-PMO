"""Hermes's own acceptance check for `assurance/run_compare.py`. The implementing agent may not edit this file."""

import os
import sys
import tempfile
import unittest
from datetime import datetime, timedelta, timezone
from pathlib import Path

sys.path.insert(0, os.getcwd())
from assurance.run_ledger import record_run  # noqa: E402
from assurance.run_compare import compare  # noqa: E402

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
        return compare(self.path, **{"workstream": "hermes", "changed_at": NOW - timedelta(hours=10), "now": NOW, **change})

    def fill(self, before, after):
        """Outcomes in time order on each side of the change: v is verified, x is not."""
        for start, side in ((11 + len(before) - 1, before), (9, after)):
            for i, mark in enumerate(side):
                self.add(start - i, "verified" if mark == "v" else "failed")

    def sides(self, **change):
        r = self.ask(**change)
        return (r["before"]["total"], r["before"]["verified"]), (r["after"]["total"], r["after"]["verified"]), r["result"]

    def test_the_runs_nearest_the_change_are_compared(self):
        self.fill("vvvxxv", "vvxxxx")
        self.assertEqual(self.sides(), ((3, 1), (3, 2), "better"))
        self.assertEqual(self.sides(runs=1), ((1, 1), (1, 1), "same"))
        self.assertEqual(self.sides(runs=6), ((6, 4), (6, 2), "worse"))

    def test_too_few_runs_on_either_side_gives_no_verdict(self):
        self.fill("xx", "vvv")
        self.assertEqual(self.sides(), ((2, 0), (3, 3), "not enough runs"))
        self.assertEqual(self.sides(workstream="quiet"), ((0, 0), (0, 0), "not enough runs"))

    def test_after_must_be_full_too(self):
        self.fill("xxx", "vv")
        self.assertEqual(self.sides(), ((3, 0), (2, 2), "not enough runs"))

    def test_edges(self):
        self.add(11, "failed")
        self.add(10, "verified")
        self.add(-1, "failed")
        self.add(9, "failed", workstream="exodus")
        self.assertEqual(self.sides(), ((1, 0), (1, 1), "not enough runs"))
        self.assertEqual(self.sides(runs=1), ((1, 0), (1, 1), "better"))
        self.add(0, "failed")
        self.assertEqual(self.sides()[1], (2, 1))
        self.assertEqual(self.sides(), self.sides(changed_at="2026-12-22T07:00:00-06:00", now=NOW.astimezone(CENTRAL)))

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
        for bad in ({"workstream": " "}, {"now": "2026-12-22T23:00:00"}, {"changed_at": "2026-12-22T13:00:00"}, {"runs": 0}, {"changed_at": NOW + timedelta(hours=1)}):
            with self.assertRaises(ValueError, msg=str(bad)):
                self.ask(**bad)


if __name__ == "__main__":
    unittest.main()
