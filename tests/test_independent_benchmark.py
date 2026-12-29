import hashlib
import json
import sqlite3
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path

from hermes.execution.db import ControllerDB
from hermes.verify.benchmark import evaluate_database, inspect_scores

BASE = "a" * 40
SHA = "b" * 40


class IndependentBenchmarkTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.root = Path(self.tmp.name)
        self.db = ControllerDB(self.root / "controller.db")
        self.manifest = self.root / "manifest.json"
        self.cases = []

    def task(self, title, *, arm, outcome, **extra):
        task, _ = self.db.enqueue_task(project_name="benchmark", repo_path=str(self.root),
            title=title, source=arm, test_command="python3 -m unittest")
        task_id = task["id"]
        self.db.claim_next_queued_task(task_id=task_id)
        self.db.update_task(task_id, expected_attempt=1, base_commit=BASE)
        run = self.db.create_execution(task_id=task_id, attempt_no=1, agent="codex", strategy=arm)
        if outcome == "pass":
            evidence = dict(status="verified", commit_sha=SHA, review_commit=SHA,
                changed_files=["calc.py"], test_exit_code=0, test_count=2, reviewer="claude",
                review_approved=True, evidence_gate_passed=True)
            self.db.finish_execution(run["run_id"], **dict(evidence, **extra))
        elif outcome == "fail":
            self.db.finish_execution(run["run_id"], status="failed")
        return task_id

    def pair(self, name, baseline, candidate):
        case = dict(id=name, baseline=self.task(name, arm="base", outcome=baseline),
                    candidate=self.task(name, arm="candidate", outcome=candidate), base_commit=BASE)
        self.cases.append(case)
        return case

    def write_manifest(self):
        raw = json.dumps({"version": 1, "cases": self.cases}).encode()
        self.manifest.write_bytes(raw)
        return hashlib.sha256(raw).hexdigest()

    def evaluate(self):
        return evaluate_database(self.db.db_path, self.manifest, self.write_manifest())

    def sql(self, command, values):
        with sqlite3.connect(self.db.db_path) as conn:
            conn.execute(command, values)

    def test_real_controller_records_and_inspect_export(self):
        self.pair("improved", "fail", "pass")
        self.pair("unchanged", "pass", "pass")
        report = self.evaluate()
        self.assertEqual(report["counts"]["candidate"]["pass"], 2)
        self.assertEqual(report["pass_rate"], {"baseline": .5, "candidate": 1.0})
        self.assertTrue(report["no_regressions"])
        self.assertEqual(report["improvements"], 1)
        self.assertEqual([x["value"] for x in inspect_scores(report, "baseline")], ["I", "C"])
        self.assertNotIn("calc.py", json.dumps(report))

    def test_regression_not_hidden_by_improvement(self):
        self.pair("worse", "pass", "fail")
        self.pair("better", "fail", "pass")
        report = self.evaluate()
        self.assertTrue(report["complete"])
        self.assertFalse(report["no_regressions"])
        self.assertEqual(report["regressions"], 1)

    def test_incomplete_is_not_success_and_cannot_export(self):
        self.pair("unfinished", "pass", "running")
        report = self.evaluate()
        self.assertFalse(report["complete"])
        self.assertEqual(report["counts"]["candidate"]["incomplete"], 1)
        with self.assertRaises(ValueError):
            inspect_scores(report, "candidate")

    def test_tampered_review_or_tests_are_invalid(self):
        case = self.pair("forged", "pass", "pass")
        for field, value, original in (("review_commit", BASE, SHA), ("reviewer", "codex", "claude"),
                ("test_count", 0, 2), ("changed_files_json", '"fake"', '["calc.py"]'),
                ("evidence_gate_passed", 0, 1)):
            with self.subTest(field=field):
                self.sql(f"UPDATE executions SET {field}=? WHERE task_id=?", (value, case["candidate"]))
                report = self.evaluate()
                self.assertEqual(report["counts"]["candidate"]["invalid"], 1)
                self.sql(f"UPDATE executions SET {field}=? WHERE task_id=?", (original, case["candidate"]))
        self.assertTrue(self.evaluate()["complete"])

    def test_mismatched_task_contract_invalidates_pair(self):
        case = self.pair("different", "pass", "pass")
        self.sql("UPDATE tasks SET test_command=? WHERE id=?", ("true", case["candidate"]))
        report = self.evaluate()
        self.assertFalse(report["complete"])
        self.assertEqual(report["counts"]["baseline"]["invalid"], 1)

    def test_missing_task_does_not_disappear_from_denominator(self):
        case = self.pair("missing", "pass", "pass")
        case["candidate"] = "does-not-exist"
        report = self.evaluate()
        self.assertEqual(report["total"], 1)
        self.assertFalse(report["no_regressions"])

    def test_retry_does_not_overwrite_first_attempt(self):
        case = self.pair("retry", "pass", "fail")
        task = case["candidate"]
        run = self.db.list_executions(task_id=task)[0]
        self.db.recover_attempt(task, expected_attempt=1, run_id=run["run_id"],
                                reason="retry", strategy="retry")
        self.db.claim_next_queued_task(task_id=task)
        retry = self.db.create_execution(task_id=task, attempt_no=2, agent="codex", strategy="retry")
        self.db.finish_execution(retry["run_id"], status="verified", commit_sha=SHA, review_commit=SHA,
            changed_files=["calc.py"], test_exit_code=0, test_count=2, reviewer="claude",
            review_approved=True, evidence_gate_passed=True)
        report = self.evaluate()
        self.assertEqual(report["counts"]["candidate"]["invalid"], 1)
        self.assertFalse(report["complete"])

    def test_different_repository_invalidates_pair(self):
        case = self.pair("repo", "pass", "pass")
        self.sql("UPDATE tasks SET repo_path=? WHERE id=?", ("another-repository", case["candidate"]))
        self.assertFalse(self.evaluate()["complete"])

    def test_failed_status_with_passing_gate_is_invalid(self):
        case = self.pair("contradiction", "pass", "fail")
        self.sql("UPDATE executions SET evidence_gate_passed=1 WHERE task_id=?", (case["candidate"],))
        self.assertEqual(self.evaluate()["counts"]["candidate"]["invalid"], 1)

    def test_verified_task_pointer_must_match(self):
        case = self.pair("pointer", "pass", "pass")
        self.sql("UPDATE tasks SET verified_commit=? WHERE id=?", (BASE, case["candidate"]))
        self.assertEqual(self.evaluate()["counts"]["candidate"]["invalid"], 1)

    def test_manifest_digest_and_duplicate_task_rejected(self):
        self.pair("case", "pass", "pass")
        digest = self.write_manifest()
        with self.assertRaises(ValueError):
            evaluate_database(self.db.db_path, self.manifest, "0" * 64)
        self.cases.append(dict(self.cases[0], id="other"))
        with self.assertRaises(ValueError):
            self.evaluate()
        self.assertNotEqual(digest, self.write_manifest())

    def test_missing_db_not_created(self):
        self.pair("missing-db", "pass", "pass")
        path = self.root / "nonexistent.db"
        with self.assertRaises(sqlite3.Error):
            evaluate_database(path, self.manifest, self.write_manifest())
        self.assertFalse(path.exists())

    def test_cli_real_read_only_export_and_exit_code(self):
        self.pair("case", "pass", "fail")
        digest = self.write_manifest()
        before = self.db.db_path.read_bytes()
        args = [sys.executable, "-m", "hermes.cli", "benchmark", "--db", str(self.db.db_path),
                "--manifest", str(self.manifest), "--manifest-sha256", digest]
        proc = subprocess.run(args, capture_output=True, text=True)
        self.assertEqual(proc.returncode, 1, proc.stderr)
        self.assertEqual(json.loads(proc.stdout)["regressions"], 1)
        proc = subprocess.run(args + ["--inspect-arm", "candidate"], capture_output=True, text=True)
        self.assertEqual(proc.returncode, 1, proc.stderr)
        self.assertEqual(json.loads(proc.stdout)[0]["value"], "I")
        self.assertEqual(self.db.db_path.read_bytes(), before)


if __name__ == "__main__":
    unittest.main()
