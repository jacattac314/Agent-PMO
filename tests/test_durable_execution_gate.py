"""Adversarial state-machine, fencing, and restart tests using disposable SQLite files."""
from __future__ import annotations

import concurrent.futures
import tempfile
import unittest
from pathlib import Path

from hermes.execution.db import ControllerDB
from hermes.execution.watchdog import ExecutionWatchdog
from hermes.policy.execution import TransitionConflict


class DurableGateTests(unittest.TestCase):
    def setUp(self) -> None:
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.db = ControllerDB(Path(self.tmp.name) / "gate.sqlite")
        self.task, _ = self.db.enqueue_task(project_name="test", repo_path=self.tmp.name, title="test")
        self.id = self.task["id"]

    def claim(self):
        return self.db.claim_next_queued_task(task_id=self.id)

    def start(self, attempt: int = 1, agent: str = "codex"):
        return self.db.create_execution(task_id=self.id, attempt_no=attempt, agent=agent, strategy="test")

    def evidence(self, **extra):
        return dict(
            dict(
                status="verified",
                commit_sha="a" * 40,
                review_commit="a" * 40,
                changed_files=["calc.py"],
                test_exit_code=0,
                test_count=2,
                reviewer="claude",
                review_approved=True,
                evidence_gate_passed=True,
            ),
            **extra,
        )

    def test_concurrent_upgrade_keeps_old_rows_and_adds_columns_once(self) -> None:
        with self.db.transaction(immediate=True) as conn:
            conn.execute("ALTER TABLE executions DROP COLUMN reviewer")
            conn.execute("ALTER TABLE executions DROP COLUMN review_commit")
        with concurrent.futures.ThreadPoolExecutor(max_workers=8) as pool:
            rows = list(pool.map(lambda _: ControllerDB(self.db.db_path).get_task(self.id), range(12)))
        self.assertEqual([row["id"] for row in rows], [self.id] * 12)
        with self.db.read_conn() as conn:
            exec_cols = {r["name"] for r in conn.execute("PRAGMA table_info(executions)").fetchall()}
        self.assertIn("reviewer", exec_cols)
        self.assertIn("review_commit", exec_cols)

    def test_unclaimed_and_disallowed_dispatch(self) -> None:
        with self.assertRaises(TransitionConflict):
            self.start()
        with self.assertRaises(TransitionConflict):
            self.db.enqueue_task(project_name="test", repo_path=self.tmp.name, title="bad", status="verified")
        self.claim()
        self.db.update_task(self.id, expected_attempt=1, status="approval_required", approved=False)
        self.assertIsNone(self.claim())
        with self.assertRaises(TransitionConflict):
            self.start()

    def test_only_one_execution_record_even_after_concurrent_dispatch(self) -> None:
        self.claim()

        def compete(_: int):
            try:
                return self.start()["run_id"]
            except TransitionConflict:
                return None

        with concurrent.futures.ThreadPoolExecutor(max_workers=6) as pool:
            self.assertEqual(sum(bool(r) for r in pool.map(compete, range(6))), 1)

    def test_verified_requires_current_evidence_and_atomic_commit(self) -> None:
        self.claim()
        run = self.start()["run_id"]
        for extra in (
            {"reviewer": None},
            {"reviewer": "codex"},
            {"review_commit": "b" * 40},
            {"test_count": 0},
            {"test_exit_code": 1},
            {"evidence_gate_passed": False},
            {"review_approved": False},
            {"changed_files": []},
        ):
            with self.subTest(extra=extra), self.assertRaises(TransitionConflict):
                self.db.finish_execution(run, **self.evidence(**extra))
        with self.assertRaises(TransitionConflict):
            self.db.update_task(self.id, expected_attempt=1, status="verified", verified_commit="a" * 40)
        self.assertEqual(self.db.get_task(self.id)["status"], "running")
        self.db.finish_execution(run, **self.evidence())
        reopened = ControllerDB(self.db.db_path)
        self.assertEqual(reopened.get_task(self.id)["verified_commit"], "a" * 40)
        self.assertEqual(reopened.list_executions(task_id=self.id)[0]["review_commit"], "a" * 40)
        with self.assertRaises(TransitionConflict):
            reopened.finish_execution(run, status="failed")

    def test_stale_worker_cannot_publish_or_overwrite_new_attempt(self) -> None:
        self.claim()
        first = self.start()["run_id"]
        self.db.finish_execution(first, status="stalled")
        self.db.recover_attempt(self.id, expected_attempt=1, run_id=first, reason="stall", strategy="retry")
        self.claim()
        second = self.start(2)["run_id"]
        with self.assertRaises(TransitionConflict):
            self.db.finish_execution(first, **self.evidence())
        with self.assertRaises(TransitionConflict):
            self.db.update_task(self.id, expected_attempt=1, last_error="old worker")
        with self.assertRaises(TransitionConflict):
            self.db.recover_attempt(self.id, expected_attempt=1, run_id=first, reason="stale", strategy="retry")
        self.db.touch_execution_heartbeat(first, now_ts=10000000000)
        self.assertEqual(self.db.list_executions(task_id=self.id)[0]["run_id"], second)
        self.db.finish_execution(second, **self.evidence())
        self.assertEqual(self.db.get_task(self.id)["status"], "verified")

    def test_watchdog_heartbeat_compare_and_restart_budget(self) -> None:
        self.claim()
        run = self.start()
        self.db.touch_execution_heartbeat(run["run_id"], now_ts=run["heartbeat_at"] + 1)
        with self.assertRaises(TransitionConflict):
            self.db.finish_execution(run["run_id"], status="stalled", expected_heartbeat=run["heartbeat_at"])
        for attempt in (1, 2, 3):
            reopened = ControllerDB(self.db.db_path)
            self.assertEqual(ExecutionWatchdog(reopened).recover_on_restart()["recovered_count"], 0)
            ExecutionWatchdog(reopened).recover_on_restart(now_ts=10000000000)
            if attempt < 3:
                self.assertEqual(self.claim()["attempt_count"], attempt + 1)
                self.start(attempt + 1)
        self.assertEqual(self.db.get_task(self.id)["status"], "escalated")
        self.assertEqual(len(self.db.list_corrective_actions(task_id=self.id)), 2)
        self.assertIsNone(self.claim())


if __name__ == "__main__":
    unittest.main()
