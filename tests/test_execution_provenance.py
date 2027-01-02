"""Controller-owned, immutable provenance for Agent Manager-style run inspection."""
import contextlib
import io
import json
import sqlite3
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

from hermes.execution.agents import AgentRunResult
from hermes.execution.cli import main
from hermes.execution.controller import HermesExecutionController
from hermes.execution.db import ControllerDB
from hermes.execution.dashboard import render_dashboard_html
from hermes.execution.evidence import TestExecutionResult
from hermes.execution.provenance import dispatch_context
from hermes.policy.execution import TransitionConflict
from tests.test_execution_controller import _init_sample_repo


def context(**overrides):
    params = dict(agent="codex", strategy="initial", effort="medium", timeout=180,
                  reviewer="independent", automatic_auditor=False, shared_server=False,
                  injected_executor=True, resumed=False, base_commit="a" * 40,
                  prompt="private task text", test_command="private test command")
    return dispatch_context(**(params | overrides))


class ExecutionProvenanceTests(unittest.TestCase):
    def test_config_fingerprint_distinguishes_settings_not_input(self):
        a = context()
        self.assertEqual(a["configuration_sha256"], context(prompt="different")["configuration_sha256"])
        self.assertNotEqual(a["input"]["prompt_sha256"], context(prompt="different")["input"]["prompt_sha256"])
        for cfg in (dict(agent="claude"), dict(timeout=179), dict(effort="high"),
                    dict(shared_server=True), dict(injected_executor=False), dict(reviewer="gemini")):
            self.assertNotEqual(a["configuration_sha256"], context(**cfg)["configuration_sha256"])
        self.assertIsNone(a["configuration"]["model_version"])
        self.assertNotIn("private task text", json.dumps(a))
        self.assertNotIn("private test command", json.dumps(a))

    def test_persist_once_and_inspect_after_restart(self):
        with tempfile.TemporaryDirectory() as tmp:
            db = ControllerDB(Path(tmp) / "queue.db")
            task, _ = db.enqueue_task(project_name="project", repo_path=tmp, title="Fix addition", test_command="private test command")
            claim = db.claim_next_queued_task(task_id=task["id"])
            run = db.create_execution(task_id=task["id"], attempt_no=claim["attempt_count"],
                                      agent="codex", strategy="initial")
            self.assertIsNone(run["dispatch_context"])
            db.update_task(task["id"], expected_attempt=claim["attempt_count"], base_commit="a" * 40)
            for invalid in (context(agent="claude"), context(base_commit="b" * 40),
                            dict(context(), configuration_sha256="0" * 64),
                            dict(context(), raw_prompt="must not store"), context(test_command="different")):
                with self.assertRaises(ValueError):
                    db.record_dispatch_context(run["run_id"], invalid)
            self.assertIsNone(db.get_execution(run["run_id"])["dispatch_context"])
            db.record_dispatch_context(run["run_id"], context())
            with self.assertRaises(TransitionConflict):
                db.record_dispatch_context(run["run_id"], context(effort="high"))
            db.finish_execution(run["run_id"], status="failed", error="fixture")
            reopened = ControllerDB(db.db_path)
            self.assertEqual(reopened.get_execution(run["run_id"])["dispatch_context"], context())
            with self.assertRaises(TransitionConflict):
                reopened.record_dispatch_context(run["run_id"], context())
            out = io.StringIO()
            with contextlib.redirect_stdout(out):
                self.assertEqual(main(["--db", str(db.db_path), "inspect-run", run["run_id"]]), 0)
            receipt = json.loads(out.getvalue())
            self.assertEqual(receipt["dispatch_context"], context())
            self.assertFalse(receipt["evidence_gate_passed"])
            self.assertEqual(receipt["status"], "failed")
            self.assertNotIn("test_output", receipt)
            self.assertNotIn("trace_events", receipt)
            html = render_dashboard_html({"controller": {"status": "stopped", "heartbeat_age_s": None,
                                                          "note": ""}, "counts": {},
                                          "recent_executions": [reopened.get_execution(run["run_id"])]})
            self.assertIn(context()["configuration_sha256"][:12], html)
            self.assertNotIn("private task text", html)

    def test_schema_upgrade_keeps_legacy_runs_unknown(self):
        with tempfile.TemporaryDirectory() as tmp:
            db = ControllerDB(Path(tmp) / "queue.db")
            task, _ = db.enqueue_task(project_name="project", repo_path=tmp, title="Fix addition", test_command="private test command")
            claim = db.claim_next_queued_task(task_id=task["id"])
            run = db.create_execution(task_id=task["id"], attempt_no=claim["attempt_count"],
                                      agent="codex", strategy="initial")
            with sqlite3.connect(db.db_path) as conn:
                conn.execute("ALTER TABLE executions DROP COLUMN dispatch_context_json")
            reopened = ControllerDB(db.db_path)
            self.assertIsNone(reopened.get_execution(run["run_id"])["dispatch_context"])

    def test_controller_records_before_worker_and_preserves_interruption(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            repo = root / "sample"
            _init_sample_repo(repo)
            db = ControllerDB(root / "queue.db")
            observations = []

            def fixture(agent, prompt, worktree, ctx):
                record = ControllerDB(db.db_path).get_execution(ctx["run_id"])
                provenance = record["dispatch_context"]
                self.assertEqual(provenance["input"]["base_commit"], ctx["worktree"].base_commit)
                self.assertEqual(provenance["configuration"]["executor"], "injected")
                self.assertEqual(provenance["configuration"]["agent"], agent)
                self.assertNotIn(prompt, json.dumps(provenance))
                observations.append(provenance)
                return AgentRunResult(ok=True, agent=agent, output="fixture")

            ctrl = HermesExecutionController(db, allowed_roots=[root], agent_executor=fixture)
            task, _ = ctrl.submit_task(project_name="sample", repo_path=repo,
                                       title="Repair addition", test_command="python -m unittest",
                                       assigned_agent="codex")
            blocked = TestExecutionResult(False, False, 127, 0, "sandbox missing",
                                          "sandbox missing", "test", environment_blocked=True)
            with patch("hermes.execution.controller.probe_execution_sandbox",
                       return_value={"ready": True, "backend": "srt"}), \
                 patch("hermes.execution.controller.run_regression_tests", return_value=blocked):
                result = ctrl.run_once()
            self.assertEqual(result["status"], "blocked_environment")
            self.assertEqual(len(observations), 1)
            record = db.list_executions(task_id=task["id"])[0]
            self.assertEqual(record["dispatch_context"], observations[0])
            self.assertEqual(record["status"], "interrupted")
            self.assertFalse(record["evidence_gate_passed"])
