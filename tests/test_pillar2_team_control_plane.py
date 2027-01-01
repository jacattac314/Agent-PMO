"""TDD tests for Hermes v2.4 Pillar 2 (Team Control Plane):
- Task 1: Multi-repo registry, idempotent run ingest & Agent Reliability Scorecard
- Task 2: Slack Block Kit approval cards, HMAC signature & single-use challenge callbacks
- Task 3: Hub Team APIs (/api/repos, /api/scorecard, /api/ingest/run, /api/integrations/slack/interactions),
          CLI `hermes scorecard`, and /ops Console Repo Switcher + Scorecard UI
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


def _init_repo(base: Path, name: str) -> Path:
    repo = base / name
    repo.mkdir(parents=True)
    (repo / "app.py").write_text("def add(a, b):\n    return a - b\n", encoding="utf-8")
    (repo / "test_app.py").write_text(
        "import unittest\nfrom app import add\nclass T(unittest.TestCase):\n    def test_add(self): self.assertEqual(add(2, 3), 5)\n",
        encoding="utf-8",
    )
    (repo / ".gitignore").write_text(".hermes/\n", encoding="utf-8")
    _git(repo, "init", "-q", "-b", "main")
    _git(repo, "add", ".")
    _git(repo, "commit", "-qm", "init")
    return repo


class Task1RegistryIngestAndScorecardTests(unittest.TestCase):
    def setUp(self) -> None:
        self._tmp = tempfile.TemporaryDirectory(prefix="hermes-p2-t1-")
        self.addCleanup(self._tmp.cleanup)
        self.tmp = Path(self._tmp.name)

    def test_repo_registry_registers_validates_roots_and_resolves_local_repos(self) -> None:
        from hermes.control.registry import RepoRegistry

        allowed = self.tmp / "workspace"
        allowed.mkdir()
        outside = self.tmp / "outside"
        outside.mkdir()
        repo_a = _init_repo(allowed, "payments")
        repo_b = _init_repo(allowed, "auth-svc")
        rogue = _init_repo(outside, "rogue")

        reg = RepoRegistry(self.tmp / "state" / "repos.json", allowed_roots=[allowed])
        entry_a = reg.register_repo("payments", local_path=str(repo_a), default_branch="main")
        self.assertEqual(entry_a["name"], "payments")
        self.assertTrue(entry_a["is_local_git"])

        reg.register_repo("auth-svc", local_path=str(repo_b), remote_url="https://github.com/acme/auth-svc")
        self.assertEqual(reg.resolve_local_repo("payments"), repo_a.resolve())
        self.assertEqual({r["name"] for r in reg.list_repos()}, {"payments", "auth-svc"})

        # Outside allowed_roots MUST be rejected
        with self.assertRaises(ValueError):
            reg.register_repo("rogue", local_path=str(rogue))

        # Invalid repo name MUST be rejected
        with self.assertRaises(ValueError):
            reg.register_repo("../escape", local_path=str(repo_a))

    def test_ingest_run_telemetry_is_idempotent_redacts_secrets_and_feeds_scorecard(self) -> None:
        from hermes.control.registry import ingest_run_telemetry
        from hermes.control.scorecard import compute_reliability_scorecard

        led = self.tmp / ".hermes" / "runs.jsonl"
        ont = self.tmp / ".hermes" / "ontology.jsonl"
        aws_key = "AKIA" + "IOSFODNN7EXAMPLE"

        # 1. Claude first-pass verified + merged on payments
        r1 = ingest_run_telemetry(
            led,
            ont,
            {
                "task_id": "ci-001",
                "repo": "payments",
                "base_branch": "main",
                "agent": "claude",
                "status": "merged",
                "outcome": "verified",
                "attempts": 1,
                "commit_sha": "1" * 40,
                "verified_commit": "1" * 40,
                "branch": "hermes/exec-ci-001-a1",
                "secret_findings": 0,
            },
        )
        self.assertTrue(r1["ingested"])
        self.assertFalse(r1["duplicate"])

        # Duplicate replay of exact same event must be idempotent
        r1_dup = ingest_run_telemetry(
            led,
            ont,
            {
                "task_id": "ci-001",
                "repo": "payments",
                "base_branch": "main",
                "agent": "claude",
                "status": "merged",
                "outcome": "verified",
                "attempts": 1,
                "commit_sha": "1" * 40,
                "verified_commit": "1" * 40,
            },
        )
        self.assertTrue(r1_dup["duplicate"])

        # 2. Claude second-attempt verified_unmerged on payments
        ingest_run_telemetry(
            led,
            ont,
            {
                "task_id": "ci-002",
                "repo": "payments",
                "base_branch": "main",
                "agent": "claude",
                "status": "verified_unmerged",
                "outcome": "verified",
                "attempts": 2,
                "verified_commit": "2" * 40,
            },
        )

        # 3. Codex rejected by anti-cheat original tests on auth-svc
        ingest_run_telemetry(
            led,
            ont,
            {
                "task_id": "ci-003",
                "repo": "auth-svc",
                "base_branch": "main",
                "agent": "codex",
                "status": "rejected",
                "outcome": "failed",
                "attempts": 1,
                "problems": [f"check 'pytest' fails with the original tests; leaked {aws_key}"],
                "secret_findings": 0,
            },
        )

        # 4. Gemini rejected by secret scan on auth-svc
        ingest_run_telemetry(
            led,
            ont,
            {
                "task_id": "ci-004",
                "repo": "auth-svc",
                "base_branch": "main",
                "agent": "gemini",
                "status": "rejected",
                "outcome": "failed",
                "attempts": 1,
                "problems": ["pre-merge secret scan detected 1 potential secret(s)"],
                "secret_findings": 1,
            },
        )

        # Raw secret must NEVER land in ledger or ontology
        self.assertNotIn(aws_key, led.read_text(encoding="utf-8"))
        self.assertNotIn(aws_key, ont.read_text(encoding="utf-8"))

        # Overall scorecard across both repos
        sc = compute_reliability_scorecard(led, ont)
        self.assertEqual(sc["summary"]["total_tasks"], 4)
        self.assertEqual(sc["summary"]["verified_tasks"], 2)
        self.assertEqual(sc["summary"]["merged_tasks"], 1)
        self.assertEqual(sc["summary"]["rejected_tasks"], 2)
        self.assertEqual(sc["summary"]["anti_cheat_catches"], 1)
        self.assertEqual(sc["summary"]["secret_blocks"], 1)
        self.assertEqual(sc["summary"]["first_pass_rate_pct"], 25.0)
        self.assertEqual(sc["summary"]["verified_rate_pct"], 50.0)

        by_agent = {row["agent"]: row for row in sc["by_agent"]}
        self.assertEqual(by_agent["claude"]["total_tasks"], 2)
        self.assertEqual(by_agent["claude"]["first_pass_rate_pct"], 50.0)
        self.assertEqual(by_agent["claude"]["verified_rate_pct"], 100.0)
        self.assertEqual(by_agent["codex"]["anti_cheat_catches"], 1)
        self.assertEqual(by_agent["gemini"]["secret_blocks"], 1)

        # Repo-filtered scorecard
        sc_pay = compute_reliability_scorecard(led, ont, repo_filter="payments")
        self.assertEqual(sc_pay["summary"]["total_tasks"], 2)
        self.assertEqual(sc_pay["summary"]["verified_rate_pct"], 100.0)


if __name__ == "__main__":
    unittest.main()
