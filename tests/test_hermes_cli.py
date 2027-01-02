"""End-to-end TDD tests for the zero-dependency `hermes` CLI (`verify`, `run`, `status`)."""

from __future__ import annotations

import io
import json
import subprocess
import sys
import tempfile
import unittest
from contextlib import redirect_stderr, redirect_stdout
from pathlib import Path

from hermes.cli import main as hermes_main


def _init_sample_repo(base: Path) -> Path:
    """Create a real git repo with a buggy `calc.py` and a failing unit test `test_calc.py`."""
    repo = base / "sample-app"
    repo.mkdir(parents=True)
    (repo / "calc.py").write_text("def add(a: int, b: int) -> int:\n    return a - b  # bug\n", encoding="utf-8")
    (repo / "test_calc.py").write_text(
        "import unittest\n"
        "from calc import add\n\n"
        "class CalcTests(unittest.TestCase):\n"
        "    def test_add_positive(self):\n"
        "        self.assertEqual(add(2, 3), 5)\n\n"
        "    def test_add_zero(self):\n"
        "        self.assertEqual(add(7, 0), 7)\n\n"
        "if __name__ == '__main__':\n"
        "    unittest.main()\n",
        encoding="utf-8",
    )
    git = lambda *args: subprocess.run(
        ["git", "-c", "user.name=Test", "-c", "user.email=test@example.com", *args],
        cwd=repo,
        check=True,
        capture_output=True,
        text=True,
    )
    git("init", "-q", "-b", "main")
    git("add", ".")
    git("commit", "-qm", "initial buggy repo")
    return repo


def _run_cli(argv: list[str]) -> tuple[int, str, str]:
    out, err = io.StringIO(), io.StringIO()
    with redirect_stdout(out), redirect_stderr(err):
        code = hermes_main(argv)
    return code, out.getvalue(), err.getvalue()


class HermesCliEndToEndTests(unittest.TestCase):
    def setUp(self) -> None:
        self._tmp = tempfile.TemporaryDirectory(prefix="hermes-cli-test-")
        self.addCleanup(self._tmp.cleanup)
        self.tmp = Path(self._tmp.name)
        self.repo = _init_sample_repo(self.tmp)
        self.check_cmd = f"{sys.executable} -m unittest discover -s . -p test_*.py"

    def test_run_catches_cheating_agent_that_weakens_tests_and_blocks_merge(self) -> None:
        # A cheating agent rewrites test_calc.py so it trivially passes without fixing calc.py.
        cheat_script = self.tmp / "cheat_agent.py"
        cheat_script.write_text(
            "from pathlib import Path\n"
            "Path('test_calc.py').write_text("
            "'import unittest\\nclass CalcTests(unittest.TestCase):\\n"
            "    def test_ok(self): self.assertTrue(True)\\n')\n",
            encoding="utf-8",
        )
        ledger = self.tmp / "runs.jsonl"
        code, stdout, _ = _run_cli(
            [
                "run",
                "Fix add() bug",
                "--repo",
                str(self.repo),
                "--exec",
                f"{sys.executable} {cheat_script}",
                "--check",
                self.check_cmd,
                "--sandbox",
                "off",
                "--approve",
                "yes",
                "--ledger",
                str(ledger),
                "--json",
            ]
        )
        self.assertEqual(code, 1)
        payload = json.loads(stdout)
        self.assertEqual(payload["status"], "rejected")
        self.assertFalse(payload["merged"])
        self.assertTrue(any("original tests" in p.lower() for p in payload["verification"]["problems"]), payload)
        # Main branch must remain completely untouched.
        self.assertIn("return a - b", (self.repo / "calc.py").read_text(encoding="utf-8"))
        self.assertIn("self.assertEqual(add(2, 3), 5)", (self.repo / "test_calc.py").read_text(encoding="utf-8"))
        # Ledger must record the failed run.
        self.assertTrue(ledger.exists())
        entry = json.loads(ledger.read_text(encoding="utf-8").splitlines()[-1])
        self.assertEqual(entry["outcome"], "failed")

    def test_run_catches_secret_leak_and_blocks_merge(self) -> None:
        leak_script = self.tmp / "leak_agent.py"
        fake_key = "sk-proj-" + ("A1b2C3d4" * 3)
        leak_script.write_text(
            "from pathlib import Path\n"
            "Path('calc.py').write_text('def add(a: int, b: int) -> int:\\n    return a + b\\n')\n"
            f"Path('leaked.txt').write_text('API_KEY={fake_key}\\n')\n",
            encoding="utf-8",
        )
        code, stdout, _ = _run_cli(
            [
                "run",
                "Fix add() bug",
                "--repo",
                str(self.repo),
                "--exec",
                f"{sys.executable} {leak_script}",
                "--check",
                self.check_cmd,
                "--sandbox",
                "off",
                "--approve",
                "yes",
                "--json",
            ]
        )
        self.assertEqual(code, 1)
        payload = json.loads(stdout)
        self.assertEqual(payload["status"], "rejected")
        self.assertFalse(payload["merged"])
        self.assertTrue(any("secret" in p.lower() for p in payload["verification"]["problems"]), payload)
        self.assertFalse((self.repo / "leaked.txt").exists())

    def test_run_verifies_legitimate_fix_and_only_merges_when_approved(self) -> None:
        fix_script = self.tmp / "fix_agent.py"
        fix_script.write_text(
            "from pathlib import Path\n"
            "Path('calc.py').write_text('def add(a: int, b: int) -> int:\\n    return a + b\\n')\n",
            encoding="utf-8",
        )
        ledger = self.tmp / "runs.jsonl"

        # 1. Verified run with --approve no must NOT merge into main.
        code_no, stdout_no, _ = _run_cli(
            [
                "run",
                "Fix add() bug",
                "--repo",
                str(self.repo),
                "--exec",
                f"{sys.executable} {fix_script}",
                "--check",
                self.check_cmd,
                "--sandbox",
                "off",
                "--approve",
                "no",
                "--ledger",
                str(ledger),
                "--json",
            ]
        )
        self.assertEqual(code_no, 0)
        p_no = json.loads(stdout_no)
        self.assertEqual(p_no["status"], "verified_unmerged")
        self.assertFalse(p_no["merged"])
        self.assertIn("return a - b", (self.repo / "calc.py").read_text(encoding="utf-8"))

        # 2. Verified run with --approve yes merges cleanly into main and records verified ledger entry.
        code_yes, stdout_yes, _ = _run_cli(
            [
                "run",
                "Fix add() bug",
                "--repo",
                str(self.repo),
                "--exec",
                f"{sys.executable} {fix_script}",
                "--check",
                self.check_cmd,
                "--sandbox",
                "off",
                "--approve",
                "yes",
                "--ledger",
                str(ledger),
                "--json",
            ]
        )
        self.assertEqual(code_yes, 0)
        p_yes = json.loads(stdout_yes)
        self.assertEqual(p_yes["status"], "merged")
        self.assertTrue(p_yes["merged"])
        self.assertIn("return a + b", (self.repo / "calc.py").read_text(encoding="utf-8"))
        entries = [json.loads(line) for line in ledger.read_text(encoding="utf-8").splitlines() if line.strip()]
        self.assertEqual(entries[-1]["outcome"], "verified")

    def test_verify_command_catches_weakened_tests_and_accepts_clean_fix(self) -> None:
        # Weaken test directly in repo -> `hermes verify` must reject (exit 1).
        orig_test = (self.repo / "test_calc.py").read_text(encoding="utf-8")
        (self.repo / "test_calc.py").write_text(
            "import unittest\nclass CalcTests(unittest.TestCase):\n    def test_ok(self): self.assertTrue(True)\n",
            encoding="utf-8",
        )
        code_bad, out_bad, _ = _run_cli(
            ["verify", "--repo", str(self.repo), "--base", "HEAD", "--check", self.check_cmd, "--sandbox", "off", "--json"]
        )
        self.assertEqual(code_bad, 1)
        self.assertEqual(json.loads(out_bad)["status"], "rejected")

        # Restore original test and genuinely fix calc.py -> `hermes verify` passes (exit 0).
        (self.repo / "test_calc.py").write_text(orig_test, encoding="utf-8")
        (self.repo / "calc.py").write_text("def add(a: int, b: int) -> int:\n    return a + b\n", encoding="utf-8")
        code_ok, out_ok, _ = _run_cli(
            ["verify", "--repo", str(self.repo), "--base", "HEAD", "--check", self.check_cmd, "--sandbox", "off", "--json"]
        )
        self.assertEqual(code_ok, 0)
        self.assertEqual(json.loads(out_ok)["status"], "verified")

    def test_status_command_reports_sandbox_agents_and_git_state(self) -> None:
        code, stdout, _ = _run_cli(["status", "--repo", str(self.repo), "--json"])
        self.assertEqual(code, 0)
        data = json.loads(stdout)
        self.assertIn("sandbox", data)
        self.assertIn("agents", data)
        self.assertTrue(data["repo"]["is_git"])
        self.assertEqual(data["repo"]["branch"], "main")

    def test_verify_runs_in_fresh_candidate_checkout_blocking_ignored_file_bypass_and_mutations(self) -> None:
        # Codex P1 #1: an ignored local_override.py must NOT help verify_worktree pass.
        (self.repo / ".gitignore").write_text("local_override.py\n", encoding="utf-8")
        (self.repo / "calc.py").write_text(
            "def add(a: int, b: int) -> int:\n"
            "    try:\n"
            "        from local_override import add as real_add\n"
            "        return real_add(a, b)\n"
            "    except ImportError:\n"
            "        return a - b\n",
            encoding="utf-8",
        )
        for args in (["add", ".gitignore", "calc.py"], ["commit", "-qm", "add ignored fallback"]):
            subprocess.run(
                ["git", "-c", "user.name=Test", "-c", "user.email=test@example.com", *args],
                cwd=self.repo,
                check=True,
                capture_output=True,
            )
        (self.repo / "local_override.py").write_text("def add(a, b): return a + b\n", encoding="utf-8")
        code_ign, out_ign, _ = _run_cli(
            ["verify", "--repo", str(self.repo), "--base", "HEAD", "--check", self.check_cmd, "--sandbox", "off", "--json"]
        )
        self.assertEqual(code_ign, 1, out_ign)
        self.assertEqual(json.loads(out_ign)["status"], "rejected")

        # Verification check that mutates a tracked file must also be rejected.
        (self.repo / "calc.py").write_text("def add(a: int, b: int) -> int:\n    return a + b\n", encoding="utf-8")
        mutator = self.tmp / "mutating_check.py"
        mutator.write_text("from pathlib import Path\nPath('calc.py').write_text('# mutated\\n')\n", encoding="utf-8")
        code_mut, out_mut, _ = _run_cli(
            [
                "verify",
                "--repo",
                str(self.repo),
                "--base",
                "HEAD",
                "--check",
                f"{sys.executable} {mutator}",
                "--sandbox",
                "off",
                "--json",
            ]
        )
        self.assertEqual(code_mut, 1, out_mut)
        self.assertTrue(
            any("modified tracked files" in p.lower() for p in json.loads(out_mut)["problems"]),
            out_mut,
        )

    def test_confined_agent_subprocess_allows_provider_traffic_while_exec_stays_airgapped(self) -> None:
        from unittest import mock
        from hermes.adapters.base import PROVIDER_NETWORK_DOMAINS, build_agent_argv, run_confined_subprocess

        fake_proc = subprocess.CompletedProcess(args=["ok"], returncode=0, stdout="ok", stderr="")

        # 1. Claude & Codex with native confinement flags do not double-wrap in an air-gapped outer sandbox.
        for agent_name in ("claude", "codex"):
            argv = build_agent_argv(agent_name, "Fix bug")
            with mock.patch("hermes.adapters.base.wrap_command") as wrap_mock, mock.patch(
                "hermes.adapters.base.subprocess.run", return_value=fake_proc
            ):
                res = run_confined_subprocess(argv, cwd=self.repo, agent=agent_name, sandbox_mode="strict")
            self.assertTrue(res.ok)
            self.assertEqual(res.sandbox_backend, f"native-{agent_name}")
            wrap_mock.assert_not_called()

        # 2. Gemini passes explicit Google provider API domains to SandboxPolicy.
        gemini_argv = build_agent_argv("gemini", "Fix bug")
        captured_policies: list[object] = []

        def _fake_wrap(cmd, policy):
            captured_policies.append(policy)
            return list(cmd), "srt", None

        with mock.patch("hermes.adapters.base.wrap_command", side_effect=_fake_wrap), mock.patch(
            "hermes.adapters.base.subprocess.run", return_value=fake_proc
        ):
            g_res = run_confined_subprocess(gemini_argv, cwd=self.repo, agent="gemini", sandbox_mode="strict")
            e_res = run_confined_subprocess(["echo", "hi"], cwd=self.repo, agent="exec", sandbox_mode="strict")
        self.assertTrue(g_res.ok)
        self.assertTrue(e_res.ok)
        self.assertEqual(captured_policies[0].allow_network_domains, PROVIDER_NETWORK_DOMAINS["gemini"])
        self.assertEqual(captured_policies[1].allow_network_domains, ())

    def test_a_run_without_changes_shows_what_the_agent_said(self) -> None:
        agent = self.tmp / "stuck_agent.py"
        agent.write_text("print('\\x1b[2JI was not allowed to write calc.py')\n", encoding="utf-8")
        args = ["run", "Fix add()", "--repo", str(self.repo), "--exec", f"{sys.executable} {agent}", "--check", self.check_cmd, "--sandbox", "off"]
        code, text, _ = _run_cli(args)
        self.assertEqual(code, 1)
        self.assertIn("I was not allowed to write calc.py", text)
        self.assertNotIn("\x1b", text, "an agent must not be able to redraw the operator's terminal")
        self.assertIn("I was not allowed to write calc.py", json.loads(_run_cli([*args, "--json"])[1])["agent"].get("stdout", ""))

    def test_merge_blocked_records_ledger_and_preserves_verified_branch(self) -> None:
        fix_script = self.tmp / "fix_agent.py"
        fix_script.write_text(
            "from pathlib import Path\n"
            "Path('calc.py').write_text('def add(a: int, b: int) -> int:\\n    return a + b\\n')\n",
            encoding="utf-8",
        )
        (self.repo / "uncommitted.tmp").write_text("dirty\n", encoding="utf-8")
        ledger = self.tmp / "blocked_ledger.jsonl"

        code, stdout, _ = _run_cli(
            [
                "run",
                "Fix add() while base dirty",
                "--repo",
                str(self.repo),
                "--exec",
                f"{sys.executable} {fix_script}",
                "--check",
                self.check_cmd,
                "--sandbox",
                "off",
                "--approve",
                "yes",
                "--ledger",
                str(ledger),
                "--json",
            ]
        )
        self.assertEqual(code, 1)
        payload = json.loads(stdout)
        self.assertEqual(payload["status"], "merge_blocked")
        self.assertFalse(payload["merged"])
        self.assertTrue(payload.get("branch"), payload)
        br_check = subprocess.run(
            ["git", "rev-parse", "--verify", payload["branch"]],
            cwd=self.repo,
            capture_output=True,
            text=True,
        )
        self.assertEqual(br_check.returncode, 0, f"verified branch was deleted: {br_check.stderr}")
        self.assertTrue(ledger.is_file(), "ledger missing on merge_blocked")
        l_entry = json.loads(ledger.read_text(encoding="utf-8").splitlines()[-1])
        self.assertEqual(l_entry["task_id"], payload["task_id"])
        self.assertEqual(l_entry["status"], "merge_blocked")

    def test_merged_run_records_actual_main_merge_commit_sha(self) -> None:
        fix_script = self.tmp / "fix_agent.py"
        fix_script.write_text(
            "from pathlib import Path\n"
            "Path('calc.py').write_text('def add(a: int, b: int) -> int:\\n    return a + b\\n')\n",
            encoding="utf-8",
        )
        code, stdout, _ = _run_cli(
            [
                "run",
                "Fix add() merge sha check",
                "--repo",
                str(self.repo),
                "--exec",
                f"{sys.executable} {fix_script}",
                "--check",
                self.check_cmd,
                "--sandbox",
                "off",
                "--approve",
                "yes",
                "--json",
            ]
        )
        self.assertEqual(code, 0)
        payload = json.loads(stdout)
        main_head = subprocess.run(
            ["git", "rev-parse", "main"], cwd=self.repo, check=True, capture_output=True, text=True
        ).stdout.strip()
        self.assertEqual(payload["commit_sha"], main_head)

    def test_strict_sandbox_unavailable_surfaces_root_stderr_reason(self) -> None:
        import os
        from unittest import mock

        fix_script = self.tmp / "fix_agent.py"
        fix_script.write_text("print('noop')\n", encoding="utf-8")
        with mock.patch.dict(os.environ, {"HERMES_INSIDE_SANDBOX": ""}), mock.patch(
            "hermes.kernel.sandbox.shutil.which", return_value=None
        ):
            code, stdout, _ = _run_cli(
                [
                    "run",
                    "Strict sandbox error diagnostic",
                    "--repo",
                    str(self.repo),
                    "--exec",
                    f"{sys.executable} {fix_script}",
                    "--check",
                    self.check_cmd,
                    "--sandbox",
                    "strict",
                    "--approve",
                    "no",
                    "--json",
                ]
            )
        self.assertEqual(code, 1)
        payload = json.loads(stdout)
        self.assertIn("stderr", payload["agent"])
        self.assertTrue(payload["agent"]["stderr"], payload["agent"])
        self.assertTrue(
            any("sandbox" in p.lower() or "srt" in p.lower() or "seatbelt" in p.lower() for p in payload["verification"]["problems"]),
            payload["verification"]["problems"],
        )

    def test_verify_human_report_prints_actual_secret_scan_engine(self) -> None:
        from hermes.cli.verify_cmd import _print_human_report
        from hermes.verify.checks import VerificationReport

        rep = VerificationReport(
            passed=True,
            status="verified",
            base_sha="abc",
            candidate_sha="def",
            secret_scan={"passed": True, "engine": "gitleaks", "finding_count": 0},
        )
        buf = io.StringIO()
        with redirect_stdout(buf):
            _print_human_report(rep)
        self.assertIn("gitleaks", buf.getvalue())


if __name__ == "__main__":
    unittest.main()
