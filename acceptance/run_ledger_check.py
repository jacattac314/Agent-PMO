"""Hermes's own acceptance check for `assurance/run_ledger.py`. The implementing agent may not edit this file."""

import os
import sys
import tempfile
import threading
import unittest
from datetime import datetime, timedelta, timezone
from pathlib import Path

sys.path.insert(0, os.getcwd())
from assurance.run_ledger import record_run, summary  # noqa: E402

NOW = datetime(2026, 12, 22, 23, 0, tzinfo=timezone.utc)


class RunLedgerAcceptance(unittest.TestCase):
    def setUp(self):
        folder = tempfile.TemporaryDirectory()
        self.addCleanup(folder.cleanup)
        self.path = Path(folder.name) / "ledger.sqlite"

    def add(self, run_id="r1", hours_ago=1.0, outcome="failed", evidence="", workstream="hermes", at=None):
        return record_run(self.path, workstream=workstream, run_id=run_id, started_at=at or (NOW - timedelta(hours=hours_ago)).isoformat(),
                          outcome=outcome, evidence=evidence)

    def counts(self, workstream="hermes", **more):
        s = summary(self.path, workstream=workstream, now=NOW, **more)
        return s["total"], s["verified"], s["failed"], s["unverified"]

    def test_counts_by_outcome(self):
        self.add("a", outcome="verified", evidence="commit abc")
        self.add("b", outcome="failed")
        self.add("c", outcome="unverified")
        self.assertEqual(self.counts(), (3, 1, 1, 1))

    def test_replay_is_ignored_and_conflict_is_refused(self):
        self.assertIs(self.add("a"), True)
        self.assertIs(self.add("a"), False)
        with self.assertRaises(ValueError):
            self.add("a", outcome="verified", evidence="commit abc")
        self.assertEqual(self.counts(), (1, 0, 1, 0))

    def test_same_moment_in_another_zone_is_the_same_run(self):
        self.assertIs(self.add("a", at="2026-12-22T22:00:00+00:00"), True)
        self.assertIs(self.add("a", at="2026-12-22T16:00:00-06:00"), False)

    def test_verified_needs_evidence(self):
        for evidence in ("", "   "):
            with self.assertRaises(ValueError):
                self.add("a", outcome="verified", evidence=evidence)
        self.assertEqual(self.counts(), (0, 0, 0, 0))

    def test_bad_input_is_refused(self):
        for bad in ({"outcome": "success"}, {"run_id": " "}, {"workstream": ""}, {"at": "2026-12-22T10:00:00"}, {"at": "yesterday"}):
            with self.assertRaises(ValueError, msg=str(bad)):
                self.add(**{"run_id": "x", **bad})

    def test_window_edges(self):
        self.add("now", hours_ago=0)
        self.add("edge", hours_ago=24)
        self.add("inside", hours_ago=23.99)
        self.add("future", hours_ago=-1)
        self.assertEqual(self.counts()[0], 2)
        self.assertEqual(self.counts(window_hours=25)[0], 3)

    def test_workstreams_are_separate(self):
        self.add("a")
        self.add("a", workstream="exodus")
        self.assertEqual((self.counts()[0], self.counts("exodus")[0]), (1, 1))

    def test_parallel_writers_lose_nothing(self):
        errors = []

        def work(n):
            try:
                for i in range(10):
                    self.add(f"r{n}-{i}")
            except Exception as exc:
                errors.append(exc)

        threads = [threading.Thread(target=work, args=(n,)) for n in range(6)]
        [t.start() for t in threads]
        [t.join() for t in threads]
        self.assertEqual((errors, self.counts()[0]), ([], 60))


if __name__ == "__main__":
    unittest.main()
