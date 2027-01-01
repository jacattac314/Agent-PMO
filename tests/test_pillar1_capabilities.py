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


class ReviewHardeningTests(unittest.TestCase):
    def setUp(self) -> None:
        self._tmp = tempfile.TemporaryDirectory(prefix="hermes-p1-rev-")
        self.addCleanup(self._tmp.cleanup)
        self.tmp = Path(self._tmp.name)

    def test_pr_card_never_prints_false_pass_on_skipped_or_failed_and_lists_redacted_findings(self) -> None:
        from hermes.verify.checks import VerificationReport
        from hermes.verify.formatters import format_github_pr_markdown

        # 1. Errored / empty secret_scan + failed run must NOT claim PASS or "No existing test files were modified"
        err_rep = VerificationReport(
            passed=False, status="rejected", base_sha="", candidate_sha="",
            problems=["invalid base ref\nline2"],
        )
        err_md = format_github_pr_markdown(err_rep, base_ref="origin/main")
        self.assertIn("NOT RUN", err_md)
        self.assertNotIn("Secret Scan:** **PASS", err_md)
        self.assertNotIn("No existing test files were modified", err_md)
        self.assertIn("Skipped", err_md)

        # 2. Explicitly skipped secret scan must show SKIPPED, not PASS
        skip_rep = VerificationReport(
            passed=True, status="verified", base_sha="a" * 40, candidate_sha="b" * 40,
            checks=[{"command": "pytest", "passed": True, "exit_code": 0, "tests_run": 1, "duration_ms": 5}],
            secret_scan={"passed": True, "finding_count": 0, "files_scanned": 0, "engine": "skipped"},
        )
        skip_md = format_github_pr_markdown(skip_rep, base_ref="origin/main")
        self.assertIn("SKIPPED", skip_md)
        self.assertNotIn("Secret Scan:** **PASS", skip_md)

        # 3. Failed secret scan shows files_scanned and redacted file:line + rule (never raw secret)
        leak_rep = VerificationReport(
            passed=False, status="rejected", base_sha="a" * 40, candidate_sha="b" * 40,
            checks=[{"command": "pytest", "passed": True, "exit_code": 0, "tests_run": 1, "duration_ms": 5}],
            secret_scan={
                "passed": False,
                "finding_count": 1,
                "files_scanned": 3,
                "engine": "builtin-diff",
                "findings": [{"file": "cfg.py", "line": 42, "rule": "aws_access_key"}],
            },
            problems=["pre-merge secret scan detected 1 potential secret(s)"],
        )
        leak_md = format_github_pr_markdown(leak_rep, base_ref="origin/main")
        self.assertIn("files_scanned=3", leak_md)
        self.assertIn("cfg.py:42", leak_md)
        self.assertIn("aws_access_key", leak_md)

    def test_release_workflow_installs_dev_checks_hermes_pmo_version_and_github_release(self) -> None:
        root = Path(__file__).resolve().parents[1]
        rel = (root / ".github" / "workflows" / "release.yml").read_text(encoding="utf-8")
        self.assertNotIn(".[hub]", rel)
        self.assertIn(".[dev]", rel)
        self.assertIn("https://pypi.org/p/hermes-pmo", rel)
        self.assertNotIn("hermes-agent", rel)
        self.assertIn("unittest discover -s tests", rel)
        self.assertIn("timeout-minutes:", rel)
        self.assertIn("gh release create", rel)
        self.assertIn("pyproject.toml", rel)

    def test_non_code_spec_files_not_misclassified_as_tests_and_cargo_sums_passed(self) -> None:
        from hermes.kernel.worktree import _is_test_file, count_tests

        for prod in ("schemas/openapi_spec.yaml", "api_spec.json", "docs/design_spec.md", "config_specs.toml", "proto/order_spec.proto"):
            self.assertFalse(_is_test_file(prod, []), f"non-code spec misclassified as test: {prod}")
        self.assertTrue(_is_test_file("TestCalculator.java", []))
        self.assertTrue(_is_test_file("OrderTestCase.java", []))
        cargo_out = (
            "test result: ok. 7 passed; 0 failed; 0 ignored;\n"
            "test result: ok. 3 passed; 0 failed; 0 ignored;\n"
            "   Doc-tests demo\n"
            "test result: ok. 0 passed; 0 failed; 0 ignored;\n"
        )
        self.assertEqual(count_tests(cargo_out), 10)

    def test_action_sticky_comment_requires_bot_author_and_closes_streams(self) -> None:
        root = Path(__file__).resolve().parents[1]
        act = (root / ".github" / "actions" / "hermes-verify" / "action.yml").read_text(encoding="utf-8")
        self.assertIn('"Bot"', act)
        self.assertIn("with urllib.request.urlopen(", act)

    def test_decision_slugifies_approval_id_and_cleans_up_kept_worktrees(self) -> None:
        import sys
        from hermes.approvals.decision import approve_and_merge_task

        repo = self.tmp / "keep_wt_repo"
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

        fix = self.tmp / "fix_keep.py"
        fix.write_text("from pathlib import Path\nPath('calc.py').write_text('def add(a, b):\\n    return a + b\\n')\n", encoding="utf-8")
        ont = repo / ".hermes" / "ontology.jsonl"
        led = repo / ".hermes" / "runs.jsonl"

        # Deferred run with --keep-worktree leaves linked worktree on disk
        c1, out1, _ = _run_cli([
            "run", "Keep wt discard", "--repo", str(repo), "--exec", f"{sys.executable} {fix}",
            "--check", f"{sys.executable} -m unittest discover -s . -p test_*.py",
            "--sandbox", "off", "--approve", "no", "--keep-worktree",
            "--ledger", str(led), "--ontology", str(ont), "--json",
        ])
        self.assertEqual(c1, 0, out1)
        r1 = json.loads(out1)

        # Discarding a kept-worktree branch must succeed (remove linked worktree + branch)
        cd, outd, _ = _run_cli([
            "discard", r1["task_id"], "--repo", str(repo), "--ledger", str(led), "--ontology", str(ont), "--json",
        ])
        self.assertEqual(cd, 0, outd)

        # Second kept-worktree run approved via "Ops Console" source_label must slugify approval_id and clean worktree
        c2, out2, _ = _run_cli([
            "run", "Keep wt approve", "--repo", str(repo), "--exec", f"{sys.executable} {fix}",
            "--check", f"{sys.executable} -m unittest discover -s . -p test_*.py",
            "--sandbox", "off", "--approve", "no", "--keep-worktree",
            "--ledger", str(led), "--ontology", str(ont), "--json",
        ])
        self.assertEqual(c2, 0, out2)
        r2 = json.loads(out2)
        res = approve_and_merge_task(repo, ont, led, r2["task_id"], actor="operator", source_label="Ops Console")
        self.assertNotIn(" ", res["approval_id"])
        self.assertTrue(res["approval_id"].startswith("approval:ops-console-"))
        wt_list = _git(repo, "worktree", "list", "--porcelain").stdout
        self.assertNotIn(r2["branch"], wt_list)

    def test_agent_retry_injects_failure_packet_records_attempt_lineage_and_never_retries_secrets(self) -> None:
        import sys
        from unittest.mock import patch
        from hermes.adapters.base import AdapterResult

        repo = self.tmp / "agent_retry_repo"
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
        ont = repo / ".hermes" / "ontology.jsonl"
        led = repo / ".hermes" / "runs.jsonl"

        seen_prompts: list[str] = []

        def fake_agent(argv, *, cwd, agent="exec", timeout=300, sandbox_mode=None):
            seen_prompts.append(" ".join(argv))
            if len(seen_prompts) == 1:
                (Path(cwd) / "calc.py").write_text("def add(a, b):\n    return a * b\n", encoding="utf-8")
            else:
                (Path(cwd) / "calc.py").write_text("def add(a, b):\n    return a + b\n", encoding="utf-8")
            return AdapterResult(agent=agent, ok=True, exit_code=0, stdout="", stderr="", duration_ms=1.0, sandbox_backend="none", command=list(argv))

        with patch("hermes.cli.run_cmd.run_confined_subprocess", side_effect=fake_agent):
            c, out, _ = _run_cli([
                "run", "Fix add bug", "--repo", str(repo), "--agent", "claude",
                "--check", f"{sys.executable} -m unittest discover -s . -p test_*.py",
                "--sandbox", "off", "--approve", "no", "--max-retries", "2",
                "--ledger", str(led), "--ontology", str(ont), "--json",
            ])
        self.assertEqual(c, 0, out)
        res = json.loads(out)
        self.assertEqual(res["attempts"], 2)
        self.assertEqual(len(seen_prompts), 2)
        self.assertIn("Prior Attempt Failure Tail", seen_prompts[1])
        # Ontology links intermediate attempt 1 to the same Task
        graph = OntologyStore(ont).lineage(f"task:{res['task_id']}")
        ids = {o["object_id"] for o in graph["objects"]}
        self.assertIn(f"agent-run:{res['task_id']}:a1", ids)

        # Secret leakage MUST NOT be retried even with --max-retries 2
        leak_calls = 0
        aws_key = "AKIA" + "IOSFODNN7EXAMPLE"

        def leak_agent(argv, *, cwd, agent="exec", timeout=300, sandbox_mode=None):
            nonlocal leak_calls
            leak_calls += 1
            (Path(cwd) / "calc.py").write_text(f"TOKEN = '{aws_key}'\ndef add(a, b):\n    return a + b\n", encoding="utf-8")
            return AdapterResult(agent=agent, ok=True, exit_code=0, stdout="", stderr="", duration_ms=1.0, sandbox_backend="none", command=list(argv))

        with patch("hermes.cli.run_cmd.run_confined_subprocess", side_effect=leak_agent):
            c_l, out_l, _ = _run_cli([
                "run", "Fix add with leak", "--repo", str(repo), "--agent", "claude",
                "--check", f"{sys.executable} -m unittest discover -s . -p test_*.py",
                "--sandbox", "off", "--approve", "no", "--max-retries", "2",
                "--ledger", str(led), "--ontology", str(ont), "--json",
            ])
        self.assertEqual(c_l, 1)
        self.assertEqual(leak_calls, 1)
        self.assertEqual(json.loads(out_l)["attempts"], 1)

    def test_verify_report_file_write_error_warns_on_stderr_not_stdout(self) -> None:
        import sys

        repo, base_sha, _ = _make_verified_repo(self.tmp, "warn_stderr")
        _git(repo, "checkout", "-q", "hermes/exec-run-t1-a1")
        # Pass an existing directory as --report-file to force OSError on write
        bad_target = self.tmp / "is_a_dir"
        bad_target.mkdir()
        code, stdout, stderr = _run_cli([
            "verify", "--repo", str(repo), "--base", base_sha,
            "--check", f"{sys.executable} -m unittest discover -s . -p test_*.py",
            "--sandbox", "off", "--json", "--report-file", str(bad_target),
        ])
        self.assertEqual(code, 0)
        parsed = json.loads(stdout)  # stdout must remain valid JSON!
        self.assertTrue(parsed["passed"])
        self.assertIn("Warning:", stderr)


if __name__ == "__main__":
    unittest.main()
