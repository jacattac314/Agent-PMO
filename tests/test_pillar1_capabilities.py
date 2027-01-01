"""TDD tests for Hermes v2.3 Pillar 1 capabilities:
- Task 1: Shared deferred-decision service (`hermes.approvals.decision`)
- Task 2: CLI `list` / `approve` / `discard` + bounded `run --max-retries`
- Task 3: GitHub PR Markdown verification formatter + `--format github-pr` + release workflow
- Task 4: Polyglot test-file detection (TS/JS, Go, Rust, Java/Kotlin)
"""

from __future__ import annotations

import json
import subprocess
import tempfile
import unittest
from pathlib import Path

from hermes.kernel.ontology import OntologyStore, record_run_lineage


def _git(repo: Path, *args: str) -> subprocess.CompletedProcess[str]:
    return subprocess.run(
        ["git", "-c", "user.name=Test", "-c", "user.email=test@example.com", *args],
        cwd=repo,
        check=True,
        capture_output=True,
        text=True,
    )


def _make_verified_repo(base: Path, name: str = "demo") -> tuple[Path, str, str]:
    repo = base / name
    repo.mkdir(parents=True)
    (repo / "calc.py").write_text("def add(a, b):\n    return a - b\n", encoding="utf-8")
    (repo / "test_calc.py").write_text(
        "import unittest\nfrom calc import add\nclass T(unittest.TestCase):\n    def test_add(self): self.assertEqual(add(2, 3), 5)\n",
        encoding="utf-8",
    )
    (repo / ".gitignore").write_text(".hermes/\n", encoding="utf-8")
    _git(repo, "init", "-q", "-b", "main")
    _git(repo, "add", ".")
    _git(repo, "commit", "-qm", "init")
    base_sha = _git(repo, "rev-parse", "HEAD").stdout.strip()

    _git(repo, "checkout", "-q", "-b", "hermes/exec-run-t1-a1")
    (repo / "calc.py").write_text("def add(a, b):\n    return a + b\n", encoding="utf-8")
    _git(repo, "commit", "-qam", "verified fix")
    v_sha = _git(repo, "rev-parse", "HEAD").stdout.strip()
    _git(repo, "checkout", "-q", "main")
    return repo, base_sha, v_sha


class Task1SharedDecisionServiceTests(unittest.TestCase):
    def setUp(self) -> None:
        self._tmp = tempfile.TemporaryDirectory(prefix="hermes-p1-t1-")
        self.addCleanup(self._tmp.cleanup)
        self.tmp = Path(self._tmp.name)

    def test_shared_decision_service_lists_approves_merges_and_enforces_guardrails(self) -> None:
        from hermes.approvals.decision import (
            DecisionError,
            approve_and_merge_task,
            discard_task_branch,
            list_pending_runs,
        )

        repo, base_sha, v_sha = _make_verified_repo(self.tmp)
        ont = repo / ".hermes" / "ontology.jsonl"
        led = repo / ".hermes" / "runs.jsonl"
        record_run_lineage(
            ont,
            repo_name=repo.name,
            base_branch="main",
            task_id="run-t1",
            task_title="Fix add",
            wt_branch="hermes/exec-run-t1-a1",
            base_commit=base_sha,
            agent_name="exec",
            agent_exit=0,
            sandbox_backend="none",
            verdict_status="verified",
            secret_findings=0,
            problems=[],
            verified_commit=v_sha,
        )
        led.parent.mkdir(parents=True, exist_ok=True)
        led.write_text(
            json.dumps({
                "task_id": "run-t1",
                "repo": repo.name,
                "base_branch": "main",
                "status": "verified_unmerged",
                "outcome": "verified",
                "branch": "hermes/exec-run-t1-a1",
                "verified_commit": v_sha,
            }) + "\n",
            encoding="utf-8",
        )

        # 1. list_pending_runs detects live branch + pinned commit match
        listed = list_pending_runs(repo, led, limit=20)
        self.assertEqual(listed["total_count"], 1)
        self.assertTrue(listed["runs"][0]["can_approve_merge"])

        # 2. Agent actor is denied with 403
        with self.assertRaises(DecisionError) as ctx_agent:
            approve_and_merge_task(repo, ont, led, "run-t1", actor="claude-agent")
        self.assertEqual(ctx_agent.exception.status_code, 403)

        # 3. Clean human operator merges pinned verified_commit into main and deletes branch
        out = approve_and_merge_task(repo, ont, led, "run-t1", actor="operator")
        self.assertTrue(out["ok"])
        self.assertEqual(out["status"], "merged")
        self.assertEqual(out["verified_commit"], v_sha)
        self.assertIn("a + b", (repo / "calc.py").read_text(encoding="utf-8"))
        self.assertEqual(_git(repo, "branch", "--list", "hermes/*").stdout.strip(), "")

        # 4. Re-approving or discarding an already-merged run fails closed with 409
        with self.assertRaises(DecisionError) as ctx_dup:
            approve_and_merge_task(repo, ont, led, "run-t1", actor="operator")
        self.assertEqual(ctx_dup.exception.status_code, 409)

        with self.assertRaises(DecisionError) as ctx_disc:
            discard_task_branch(repo, ont, led, "run-t1", actor="operator")
        self.assertEqual(ctx_disc.exception.status_code, 409)

        self.assertEqual(len(OntologyStore(ont).list_objects("MergedCommit")), 1)


if __name__ == "__main__":
    unittest.main()
