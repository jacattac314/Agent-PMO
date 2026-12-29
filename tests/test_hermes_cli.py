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


if __name__ == "__main__":
    unittest.main()
