import tempfile
import unittest
from concurrent.futures import ThreadPoolExecutor
from datetime import datetime, timedelta, timezone
from pathlib import Path

from assurance.run_ledger import record_run, summary

NOW = datetime(2026, 1, 2, 12, 0, tzinfo=timezone.utc)


class RunLedgerTests(unittest.TestCase):
    def setUp(self):
        directory = tempfile.TemporaryDirectory()
        self.addCleanup(directory.cleanup)
        self.path = Path(directory.name) / "runs.db"

    def add(self, run_id="r1", **changes):
        run = dict(workstream="w", run_id=run_id, started_at=NOW, outcome="failed")
        run.update(changes)
        return record_run(self.path, **run)

    def count(self, workstream="w", now=NOW, **options):
        return summary(self.path, workstream=workstream, now=now, **options)

    def assert_counts(self, verified=0, failed=0, unverified=0, **query):
        expected = dict(
            total=verified + failed + unverified,
            verified=verified,
            failed=failed,
            unverified=unverified,
        )
        self.assertEqual(self.count(**query), expected)

    def test_counts_each_outcome_from_the_stored_file(self):
        self.assertTrue(self.add("a", outcome="verified", evidence="ci:1"))
        self.assertTrue(self.add("b"))
        self.assertTrue(self.add("c"))
        self.assertTrue(self.add("d", outcome="unverified"))
        self.assertTrue(self.path.is_file())
        self.assert_counts(verified=1, failed=2, unverified=1)

    def test_empty_ledger_counts_zero(self):
        self.assert_counts()

    def test_verified_needs_evidence(self):
        for evidence in ("", "  \n\t"):
            with self.subTest(evidence=evidence), self.assertRaises(ValueError):
                self.add(outcome="verified", evidence=evidence)
        self.assert_counts()

    def test_invalid_input_is_rejected(self):
        naive = NOW.replace(tzinfo=None)
        cases = [
            dict(workstream=" "),
            dict(run_id=""),
            dict(outcome="passed"),
            dict(started_at=naive),
            dict(started_at=naive.isoformat()),
            dict(started_at="not a time"),
        ]
        for changes in cases:
            with self.subTest(changes=changes), self.assertRaises(ValueError):
                self.add(**changes)
        for options in (dict(now=naive), dict(workstream=""), dict(window_hours=0)):
            with self.subTest(options=options), self.assertRaises(ValueError):
                self.count(**options)
        self.assert_counts()

    def test_replay_in_another_time_zone_is_ignored(self):
        self.assertTrue(self.add(started_at="2026-01-02T12:00:00Z"))
        self.assertFalse(self.add(started_at="2026-01-02T12:00:00Z"))
        self.assertFalse(self.add(started_at="2026-01-02T17:30:00+05:30"))
        self.assertFalse(self.add(started_at=NOW.astimezone(timezone(timedelta(hours=-8)))))
        self.assert_counts(failed=1)

    def test_conflicting_replay_raises_and_keeps_the_original(self):
        self.add(evidence="log:1")
        cases = [
            dict(started_at=NOW - timedelta(microseconds=1), evidence="log:1"),
            dict(outcome="unverified", evidence="log:1"),
            dict(evidence="log:2"),
        ]
        for changes in cases:
            with self.subTest(changes=changes), self.assertRaises(ValueError):
                self.add(**changes)
        self.assertFalse(self.add(evidence="log:1"))
        self.assert_counts(failed=1)

    def test_run_ids_and_counts_are_per_workstream(self):
        self.assertTrue(self.add())
        self.assertTrue(self.add(workstream="other", outcome="unverified"))
        self.assert_counts(failed=1)
        self.assert_counts(unverified=1, workstream="other")

    def test_window_excludes_start_and_includes_now(self):
        tick = timedelta(microseconds=1)
        start = NOW - timedelta(hours=24)
        for number, moment in enumerate((start, start + tick, NOW, NOW + tick)):
            self.add(str(number), started_at=moment)
        self.assert_counts(failed=2)
        self.assert_counts(failed=2, now="2026-01-02T07:00:00-05:00")
        self.assert_counts(failed=1, window_hours=1)
        self.assert_counts(failed=3, window_hours=25)

    def test_parallel_writers_lose_nothing(self):
        with ThreadPoolExecutor(max_workers=8) as pool:
            results = list(pool.map(lambda n: self.add(str(n)), range(80)))
        self.assertEqual(results, [True] * 80)
        self.assert_counts(failed=80)

    def test_parallel_replays_record_once(self):
        with ThreadPoolExecutor(max_workers=8) as pool:
            results = list(pool.map(lambda _: self.add(), range(40)))
        self.assertEqual(results.count(True), 1)
        self.assert_counts(failed=1)


if __name__ == "__main__":
    unittest.main()
