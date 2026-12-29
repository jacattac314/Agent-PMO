"""Specialization routing cannot manufacture success or override agent eligibility."""
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch
from hermes.execution.controller import HermesExecutionController
from hermes.execution.db import ControllerDB
from hermes.policy.specialization import SkillScore, choose_worker


class SpecializationTests(unittest.TestCase):
    def test_cold_start_explores_and_excludes_ineligible(self):
        scores = {"gemini": SkillScore(50, 50, 1), "codex": SkillScore(3, 3, 30)}
        self.assertEqual(choose_worker(["codex", "claude"], scores), "claude")
        self.assertIsNone(choose_worker([], scores))

    def test_verified_rate_then_speed_and_periodic_exploration(self):
        scores = {"codex": SkillScore(4, 1, 20), "claude": SkillScore(3, 3, 90)}
        self.assertEqual(choose_worker(["codex", "claude"], scores), "claude")
        scores = {"codex": SkillScore(3, 1, 20), "claude": SkillScore(7, 7, 90)}
        self.assertEqual(choose_worker(["codex", "claude"], scores), "codex")

    def test_records_are_category_scoped_and_only_completed_attempts_count(self):
        with tempfile.TemporaryDirectory() as path:
            db = ControllerDB(Path(path) / "db.sqlite")
            def record(i, agent, outcome, specialty="backend", project="p"):
                task, _ = db.enqueue_task(project_name=project, repo_path=path, title=f"task {i}",
                    specialty=specialty)
                db.claim_next_queued_task(task_id=task["id"])
                run = db.create_execution(task_id=task["id"], attempt_no=1, agent=agent, strategy="test")
                if outcome:
                    evidence = dict(commit_sha="a"*40, review_commit="a"*40, changed_files=["a.py"],
                        test_exit_code=0, test_count=1, review_approved=True, evidence_gate_passed=True,
                        reviewer="local") if outcome == "verified" else {}
                    db.finish_execution(run["run_id"], status=outcome, **evidence)
            for i in range(4):
                record(i, "codex", "failed")
            for i in range(4, 7):
                record(i, "claude", "verified")
            record(8, "claude", None)
            record(9, "codex", "verified", "frontend")
            record(10, "codex", "verified", project="other")
            scores = db.specialization_scores("p", "backend")
            self.assertEqual((scores["codex"].attempts, scores["codex"].verified), (4, 0))
            self.assertEqual((scores["claude"].attempts, scores["claude"].verified), (3, 3))
            controller = HermesExecutionController(db, allowed_roots=[Path(path)])
            with patch("hermes.execution.controller.discover_available_agents", return_value={
                "codex":{"available":True}, "claude":{"available":True}, "gemini":{"available":True}}):
                self.assertEqual(controller._choose_agent("auto", project_name="p", specialty="backend"), "claude")
                self.assertEqual(controller._choose_agent("auto"), "codex")
                self.assertEqual(controller._choose_agent("codex", project_name="p", specialty="backend"), "codex")

    def test_unproven_local_worker_does_not_consume_retry_budget(self):
        with tempfile.TemporaryDirectory() as path:
            db = ControllerDB(Path(path) / "db.sqlite")
            controller = HermesExecutionController(db, allowed_roots=[Path(path)])
            task, _ = controller.submit_task(project_name="demo", repo_path=path,
                title="Implement backend", specialty="backend", test_command="python -m unittest")
            with patch("hermes.execution.controller.discover_available_agents", return_value={
                "local":{"available":True}, "gemini":{"available":True}}):
                result = controller.run_once(task_id=task["id"])
            self.assertEqual(result["status"], "queued")
            self.assertEqual(result["task"]["corrective_attempts"], 0)
            self.assertEqual(db.list_executions(task_id=task["id"]), [])

    def test_conversation_never_crosses_worker_providers(self):
        with tempfile.TemporaryDirectory() as path:
            db = ControllerDB(Path(path) / "db.sqlite")
            task, _ = db.enqueue_task(project_name="p", repo_path=path, title="retry")
            task_id = task["id"]
            db.claim_next_queued_task(task_id=task_id)
            run = db.create_execution(task_id=task_id, attempt_no=1, agent="codex", strategy="first")
            db.finish_execution(run["run_id"], status="failed", conversation_id="codex-session")
            db.recover_attempt(task_id, expected_attempt=1, run_id=run["run_id"], reason="failure", strategy="retry")
            second = db.claim_next_queued_task(task_id=task_id)
            controller = HermesExecutionController(db)
            self.assertEqual(controller._continuation(second, "codex"), "codex-session")
            self.assertIsNone(controller._continuation(second, "claude"))
            db.update_task(task_id, expected_attempt=2, agent_conversation_id="stale-codex-session")
            run = db.create_execution(task_id=task_id, attempt_no=2, agent="claude", strategy="retry")
            db.finish_execution(run["run_id"], status="failed")
            db.recover_attempt(task_id, expected_attempt=2, run_id=run["run_id"], reason="failure", strategy="retry2")
            third = db.claim_next_queued_task(task_id=task_id)
            self.assertIsNone(controller._continuation(third, "claude"))



if __name__ == "__main__":
    unittest.main()
