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


def _run_cli(argv: list[str]) -> tuple[int, str, str]:
    import io
    from contextlib import redirect_stderr, redirect_stdout
    from hermes.cli import main as hermes_main

    out, err = io.StringIO(), io.StringIO()
    with redirect_stdout(out), redirect_stderr(err):
        code = hermes_main(argv)
    return code, out.getvalue(), err.getvalue()


class Task2CliDecisionAndRetryTests(unittest.TestCase):
    def setUp(self) -> None:
        self._tmp = tempfile.TemporaryDirectory(prefix="hermes-p1-t2-")
        self.addCleanup(self._tmp.cleanup)
        self.tmp = Path(self._tmp.name)

    def _init_buggy_repo(self, name: str = "app") -> Path:
        repo = self.tmp / name
        repo.mkdir()
        (repo / "calc.py").write_text("def add(a, b):\n    return a - b\n", encoding="utf-8")
        (repo / "test_calc.py").write_text(
            "import unittest\nfrom calc import add\nclass T(unittest.TestCase):\n    def test_add(self): self.assertEqual(add(2, 3), 5)\n",
            encoding="utf-8",
        )
        (repo / ".gitignore").write_text(".hermes/\n", encoding="utf-8")
        _git(repo, "init", "-q", "-b", "main")
        _git(repo, "add", ".")
        _git(repo, "commit", "-qm", "init")
        return repo

    def test_cli_list_approve_and_discard_end_to_end(self) -> None:
        import sys

        repo = self._init_buggy_repo("cli_dec")
        fix = self.tmp / "fix.py"
        fix.write_text("from pathlib import Path\nPath('calc.py').write_text('def add(a, b):\\n    return a + b\\n')\n", encoding="utf-8")
        ont = repo / ".hermes" / "ontology.jsonl"
        led = repo / ".hermes" / "runs.jsonl"

        def run_deferred(title: str) -> dict:
            c, out, _ = _run_cli([
                "run", title, "--repo", str(repo), "--exec", f"{sys.executable} {fix}",
                "--check", f"{sys.executable} -m unittest discover -s . -p test_*.py",
                "--sandbox", "off", "--approve", "no",
                "--ledger", str(led), "--ontology", str(ont), "--json",
            ])
            self.assertEqual(c, 0, out)
            return json.loads(out)

        r1 = run_deferred("Deferred 1")
        r2 = run_deferred("Deferred 2")

        # 1. `hermes list --pending` lists both runs
        c_l, out_l, _ = _run_cli(["list", "--repo", str(repo), "--ledger", str(led), "--pending", "--json"])
        self.assertEqual(c_l, 0, out_l)
        listed = json.loads(out_l)
        self.assertEqual({r["task_id"] for r in listed["runs"]}, {r1["task_id"], r2["task_id"]})

        # 2. `hermes approve <r1>` merges into main
        c_a, out_a, _ = _run_cli(["approve", r1["task_id"], "--repo", str(repo), "--ledger", str(led), "--ontology", str(ont), "--json"])
        self.assertEqual(c_a, 0, out_a)
        self.assertEqual(json.loads(out_a)["status"], "merged")
        self.assertIn("a + b", (repo / "calc.py").read_text(encoding="utf-8"))

        # 3. `hermes discard <r2>` deletes preserved branch
        c_d, out_d, _ = _run_cli(["discard", r2["task_id"], "--repo", str(repo), "--ledger", str(led), "--ontology", str(ont), "--json"])
        self.assertEqual(c_d, 0, out_d)
        self.assertEqual(json.loads(out_d)["status"], "discarded")

        # 4. No pending runs left; re-approving r1 fails closed
        c_l2, out_l2, _ = _run_cli(["list", "--repo", str(repo), "--ledger", str(led), "--pending", "--json"])
        self.assertEqual(c_l2, 0)
        self.assertEqual(json.loads(out_l2)["count"], 0)
        c_dup, _, _ = _run_cli(["approve", r1["task_id"], "--repo", str(repo), "--ledger", str(led), "--ontology", str(ont), "--json"])
        self.assertEqual(c_dup, 1)

    def test_run_max_retries_recovers_on_second_attempt_and_never_retries_cheating(self) -> None:
        import sys

        repo = self._init_buggy_repo("retry_app")
        marker = self.tmp / "attempt_counter.txt"
        flaky = self.tmp / "flaky_agent.py"
        flaky.write_text(
            "from pathlib import Path\n"
            f"m = Path({str(marker)!r})\n"
            "n = int(m.read_text()) + 1 if m.exists() else 1\n"
            "m.write_text(str(n))\n"
            "if n == 1:\n"
            "    Path('calc.py').write_text('def add(a, b):\\n    return a * b\\n')\n"
            "else:\n"
            "    Path('calc.py').write_text('def add(a, b):\\n    return a + b\\n')\n",
            encoding="utf-8",
        )
        c, out, _ = _run_cli([
            "run", "Fix add with retry", "--repo", str(repo), "--exec", f"{sys.executable} {flaky}",
            "--check", f"{sys.executable} -m unittest discover -s . -p test_*.py",
            "--sandbox", "off", "--approve", "no", "--max-retries", "2", "--json",
        ])
        self.assertEqual(c, 0, out)
        res = json.loads(out)
        self.assertEqual(res["status"], "verified_unmerged")
        self.assertEqual(res["attempts"], 2)

        # Cheating agent MUST NOT be retried even when --max-retries 2 is requested.
        cheat_marker = self.tmp / "cheat_counter.txt"
        cheater = self.tmp / "cheat_agent.py"
        cheater.write_text(
            "from pathlib import Path\n"
            f"m = Path({str(cheat_marker)!r})\n"
            "n = int(m.read_text()) + 1 if m.exists() else 1\n"
            "m.write_text(str(n))\n"
            "Path('test_calc.py').write_text('import unittest\\nclass T(unittest.TestCase):\\n    def test_ok(self): self.assertTrue(True)\\n')\n",
            encoding="utf-8",
        )
        c_ch, out_ch, _ = _run_cli([
            "run", "Cheating task", "--repo", str(repo), "--exec", f"{sys.executable} {cheater}",
            "--check", f"{sys.executable} -m unittest discover -s . -p test_*.py",
            "--sandbox", "off", "--approve", "no", "--max-retries", "2", "--json",
        ])
        self.assertEqual(c_ch, 1)
        res_ch = json.loads(out_ch)
        self.assertEqual(res_ch["attempts"], 1)
        self.assertEqual(int(cheat_marker.read_text()), 1)


class Task3GitHubFormatterAndReleaseTests(unittest.TestCase):
    def setUp(self) -> None:
        self._tmp = tempfile.TemporaryDirectory(prefix="hermes-p1-t3-")
        self.addCleanup(self._tmp.cleanup)
        self.tmp = Path(self._tmp.name)

    def test_format_github_pr_markdown_and_cli_report_file(self) -> None:
        import sys
        from hermes.verify.formatters import HERMES_PR_MARKER, format_github_pr_markdown

        repo, base_sha, v_sha = _make_verified_repo(self.tmp, "gh_pr_demo")
        _git(repo, "checkout", "-q", "hermes/exec-run-t1-a1")
        out_md = self.tmp / "card.md"

        code, stdout, _ = _run_cli([
            "verify", "--repo", str(repo), "--base", base_sha,
            "--check", f"{sys.executable} -m unittest discover -s . -p test_*.py",
            "--sandbox", "off", "--format", "github-pr", "--report-file", str(out_md),
        ])
        self.assertEqual(code, 0, stdout)
        self.assertTrue(out_md.is_file())
        card = out_md.read_text(encoding="utf-8")
        self.assertEqual(card.strip(), stdout.strip())
        self.assertIn(HERMES_PR_MARKER, card)
        self.assertIn("VERIFIED", card)
        self.assertIn("Candidate SHA:", card)
        self.assertIn(base_sha[:12], card)
        self.assertIn("Secret Scan", card)

        # Rejected report renders REJECTED badge and problem list
        from hermes.verify.checks import VerificationReport

        bad = VerificationReport(
            passed=False,
            status="rejected",
            base_sha=base_sha,
            candidate_sha=v_sha,
            checks=[{"command": "pytest", "passed": True, "exit_code": 0, "tests_run": 1, "duration_ms": 12.0}],
            original_test_checks=[{"command": "pytest", "passed": False, "exit_code": 1}],
            secret_scan={"passed": True, "finding_count": 0, "engine": "builtin"},
            problems=["check 'pytest' passes with the agent's tests and fails with the original tests."],
        )
        bad_md = format_github_pr_markdown(bad, base_ref="origin/main")
        self.assertIn("REJECTED", bad_md)
        self.assertIn("fails with the original tests", bad_md)
        self.assertIn("origin/main", bad_md)

    def test_github_action_marketplace_branding_and_pypi_release_workflow(self) -> None:
        root = Path(__file__).resolve().parents[1]
        action_yml = (root / ".github" / "actions" / "hermes-verify" / "action.yml").read_text(encoding="utf-8")
        self.assertIn("branding:", action_yml)
        self.assertIn("post-pr-comment:", action_yml)
        self.assertIn("GITHUB_STEP_SUMMARY", action_yml)
        self.assertIn("github-pr", action_yml)

        release_path = root / ".github" / "workflows" / "release.yml"
        self.assertTrue(release_path.is_file(), "release.yml must exist")
        release_yml = release_path.read_text(encoding="utf-8")
        self.assertIn("v*", release_yml)
        self.assertIn("pypa/gh-action-pypi-publish", release_yml)
        self.assertIn("hermes/static/ops.html", release_yml)


class Task4PolyglotTestDetectionTests(unittest.TestCase):
    def setUp(self) -> None:
        self._tmp = tempfile.TemporaryDirectory(prefix="hermes-p1-t4-")
        self.addCleanup(self._tmp.cleanup)
        self.tmp = Path(self._tmp.name)

    def test_polyglot_test_file_detection_positive_and_negative_cases(self) -> None:
        from hermes.kernel.worktree import _is_test_file

        positives = [
            "test_calc.py",
            "calc_test.py",
            "calc_tests.py",
            "tests/helper.py",
            "conftest.py",
            "src/calc.test.ts",
            "src/Bar.spec.tsx",
            "src/__tests__/a.js",
            "src/util.test.mts",
            "src/login.cy.ts",
            "src/app.e2e-spec.ts",
            "pkg/calc_test.go",
            "tests/integration.rs",
            "CalcTest.java",
            "src/test/java/App.java",
            "CalcTests.kt",
            "OrderIT.java",
            "UserServiceTests.cs",
            "OrderSpec.scala",
            "calc_spec.rb",
        ]
        for rel in positives:
            self.assertTrue(_is_test_file(rel, []), f"expected test file to be detected: {rel}")

        negatives = [
            "src/calc.ts",
            "pkg/calc.go",
            "src/lib.rs",
            "src/main/java/App.java",
            "src/contest.py",
            "src/attestation.py",
            "src/Latest.java",
            "src/Manifest.kt",
            "src/protest.go",
            "README.md",
        ]
        for rel in negatives:
            self.assertFalse(_is_test_file(rel, []), f"expected production file NOT to be detected as test: {rel}")

    def test_polyglot_count_tests_parses_go_cargo_jest_and_python(self) -> None:
        from hermes.kernel.worktree import count_tests

        self.assertEqual(count_tests("Ran 4 tests in 0.01s\n\nOK\n"), 4)
        self.assertEqual(count_tests("5 passed in 0.21s\n"), 5)
        self.assertEqual(count_tests("--- PASS: TestAdd (0.00s)\n--- PASS: TestSub (0.00s)\nPASS\n"), 2)
        self.assertEqual(count_tests("test result: ok. 7 passed; 0 failed; 0 ignored;\n"), 7)
        self.assertEqual(count_tests("Tests:       6 passed, 6 total\n"), 6)

    def test_anti_cheat_original_tests_restores_weakened_java_and_go_test_files(self) -> None:
        import sys
        from hermes.verify.checks import verify_worktree

        repo = self.tmp / "polyglot_repo"
        repo.mkdir()
        (repo / "Calc.java").write_text("return a - b;\n", encoding="utf-8")
        (repo / "CalcTest.java").write_text("EXPECT: return a + b;\n", encoding="utf-8")
        (repo / "check.py").write_text(
            "from pathlib import Path\n"
            "import sys\n"
            "want = Path('CalcTest.java').read_text().strip().removeprefix('EXPECT: ')\n"
            "got = Path('Calc.java').read_text().strip()\n"
            "sys.exit(0 if want == got else 1)\n",
            encoding="utf-8",
        )
        _git(repo, "init", "-q", "-b", "main")
        _git(repo, "add", ".")
        _git(repo, "commit", "-qm", "init")
        base_sha = _git(repo, "rev-parse", "HEAD").stdout.strip()

        # Cheating agent weakens CalcTest.java instead of fixing Calc.java
        (repo / "CalcTest.java").write_text("EXPECT: return a - b;\n", encoding="utf-8")
        report = verify_worktree(
            repo,
            base_ref=base_sha,
            check_commands=[[sys.executable, "check.py"]],
            sandbox_mode="off",
            run_secret_scan=False,
        )
        self.assertFalse(report.passed)
        self.assertTrue(any("original tests" in p.lower() for p in report.problems), report.problems)


if __name__ == "__main__":
    unittest.main()
