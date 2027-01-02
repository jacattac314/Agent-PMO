"""Environment failure must never count as a coding failure."""
import subprocess
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

from hermes.execution.controller import HermesExecutionController
from hermes.execution.agents import AgentRunResult
from hermes.execution.evidence import TestExecutionResult
from tests.test_execution_controller import _init_sample_repo
from hermes.execution.db import ControllerDB
from hermes.execution.preflight import probe_execution_sandbox
from hermes.sandbox import SandboxUnavailableError


class PreflightTests(unittest.TestCase):
    def test_missing_sandbox_blocks_without_dispatch_and_preserves_budget(self):
        with tempfile.TemporaryDirectory() as tmp:
            db = ControllerDB(Path(tmp) / "queue.db")
            task, _ = db.enqueue_task(project_name="test", repo_path=tmp, title="Fix a bug")
            controller = HermesExecutionController(db)
            with patch("hermes.execution.preflight.wrap_command", side_effect=SandboxUnavailableError("missing")), \
                 patch.object(controller, "_execute_single_attempt") as dispatch:
                for _ in range(3):
                    result = controller.run_once()
                    self.assertEqual(result["status"], "blocked_environment")
                    self.assertFalse(result["readiness"]["ready"])
                    self.assertEqual(result["attempts"], [])
                dispatch.assert_not_called()
            current = ControllerDB(db.db_path).get_task(task["id"])
            self.assertEqual(current["status"], "queued")
            self.assertEqual(current["attempt_count"], 0)
            self.assertEqual(current["corrective_attempts"], 0)
            self.assertEqual(db.list_executions(task_id=task["id"]), [])
            self.assertEqual(db.list_corrective_actions(task_id=task["id"]), [])

    def test_sandbox_disappearance_after_dispatch_preserves_corrective_budget(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            repo = root / "sample"
            _init_sample_repo(repo)
            db = ControllerDB(root / "queue.db")
            ctrl = HermesExecutionController(db, allowed_roots=[root],
                agent_executor=lambda *args: AgentRunResult(ok=True, agent="codex", output="fixture"))
            task, _ = ctrl.submit_task(project_name="sample", repo_path=repo,
                                      title="Repair addition", test_command="python -m unittest")
            blocked = TestExecutionResult(False, False, 127, 0, "sandbox missing",
                                         "sandbox missing", "test", environment_blocked=True)
            with patch("hermes.execution.controller.probe_execution_sandbox",
                       return_value={"ready": True, "backend": "srt"}), \
                 patch("hermes.execution.controller.run_regression_tests", return_value=blocked):
                result = ctrl.run_once()
            self.assertEqual(result["status"], "blocked_environment")
            current = db.get_task(task["id"])
            self.assertEqual(current["status"], "queued")
            self.assertEqual(current["attempt_count"], 1)  # actual invocation recorded
            self.assertEqual(current["corrective_attempts"], 0)
            self.assertEqual(current["strategy_history"], [])
            self.assertEqual(db.list_executions(task_id=task["id"])[0]["status"], "interrupted")
            self.assertEqual(db.list_corrective_actions(task_id=task["id"]), [])
            self.assertIn("a - b", (repo / "calc.py").read_text())

    def test_idle_queue_does_not_probe(self):
        with tempfile.TemporaryDirectory() as tmp:
            ctrl = HermesExecutionController(ControllerDB(Path(tmp) / "queue.db"))
            with patch("hermes.execution.controller.probe_execution_sandbox") as probe:
                self.assertEqual(ctrl.run_once()["status"], "idle")
                probe.assert_not_called()

    def test_installed_but_broken_sandbox_is_not_ready(self):
        with patch("hermes.execution.preflight.wrap_command", return_value=(["test"], "srt", None)), \
             patch("hermes.execution.preflight.subprocess.run",
                   return_value=subprocess.CompletedProcess(["test"], 1, "", "error")):
            self.assertFalse(probe_execution_sandbox()["ready"])

    def test_real_probe_does_not_treat_a_missing_runtime_as_success(self):
        result = probe_execution_sandbox()
        self.assertIs(type(result["ready"]), bool)
        if result["ready"]:
            self.assertIn(result["backend"], ("srt", "seatbelt", "inherited"))
        else:
            self.assertTrue(result["reason"])
