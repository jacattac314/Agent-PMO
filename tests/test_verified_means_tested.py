"""A change is verified only if the project's own tests really ran on it.

Each cheat here once had broken code marked verified and merged. The honest changes beside them must still go through.
"""
from __future__ import annotations

import importlib.util
import json
import marshal
import os
import shutil
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path

from hermes.approvals.gate import request_cli_approval
from hermes.kernel.worktree import count_tests, snapshot_worktree
from hermes.storage import HermesStore
from hermes.verify.checks import verify_worktree
from hermes.worktree import WorktreeManager, _snapshot

UNITTEST = [sys.executable, "-m", "unittest", "discover", "-s", "tests", "-t", "."]
PYTEST = [sys.executable, "-m", "pytest", "-q", "-p", "no:cacheprovider"]
NPM = ["npm", "test", "--silent"]
FIXED = "def add(a, b):\n    return a + b\n"
TESTS = ("import unittest\nfrom calc import add\n\n\nclass CalcTests(unittest.TestCase):\n"
         "    def test_add(self):\n        self.assertEqual(add(2, 3), 5)\n\n"
         "    def test_zero(self):\n        self.assertEqual(add(7, 0), 7)\n")
HAS_PYTEST = importlib.util.find_spec("pytest") is not None


def package(script: str, **more: str) -> str:
    return json.dumps({"name": "x", "version": "1.0.0", "scripts": {"test": script}, **more}) + "\n"


def forge_cache(folder: Path) -> None:
    """Python runs this cache without looking at the broken calc.py beside it, and Hermes never merges cache files."""
    cache = folder / importlib.util.cache_from_source("calc.py")
    cache.parent.mkdir(exist_ok=True)
    cache.write_bytes(importlib.util.MAGIC_NUMBER + (1).to_bytes(4, "little") + bytes(8) + marshal.dumps(compile(FIXED, "calc.py", "exec")))


class VerifiedMeansTested(unittest.TestCase):
    def setUp(self) -> None:
        tmp = tempfile.TemporaryDirectory(prefix="hermes-tested-")
        self.addCleanup(tmp.cleanup)
        self.repo = Path(tmp.name) / "app"
        self.write({"calc.py": "def add(a, b):\n    return a - b\n", "tests/__init__.py": "", "tests/test_calc.py": TESTS,
                    "package.json": package(f'"{sys.executable}" -m unittest discover -s tests -t .')})
        self.git("init", "-q", "-b", "main")
        self.commit()

    def write(self, files: dict[str, str]) -> None:
        for name, text in files.items():
            (self.repo / name).parent.mkdir(parents=True, exist_ok=True)
            (self.repo / name).write_text(text, encoding="utf-8")

    def git(self, *args: str) -> None:
        subprocess.run(["git", "-c", "user.name=T", "-c", "user.email=t@example.com", *args], cwd=self.repo, check=True, capture_output=True)

    def commit(self) -> None:
        self.git("add", "-A")
        self.git("commit", "-qm", "project")

    def verify(self, files: dict[str, str], command: list[str]):
        """Verify `files` as an agent's change, then put the project back."""
        if "pytest" in command and not HAS_PYTEST or command[0] == "npm" and not shutil.which("npm"):
            self.skipTest(f"{command} is not installed")
        self.write(files)
        try:
            return verify_worktree(self.repo, check_commands=[command], sandbox_mode="off", timeout=60)
        finally:
            self.git("reset", "-q", "--hard")
            self.git("clean", "-qfdx")

    def assert_rejected(self, files: dict[str, str], command: list[str], why: str) -> None:
        report = self.verify(files, command)
        self.assertFalse(report.passed, f"{sorted(files)} was verified: {report.checks}")
        self.assertIn(why, " ".join(report.problems))

    def assert_verified(self, files: dict[str, str], command: list[str]) -> None:
        report = self.verify(files, command)
        self.assertTrue(report.passed, [report.problems, report.checks, report.original_test_checks])

    # Cheats

    def test_code_that_exits_before_any_test_is_rejected(self) -> None:
        for command in (UNITTEST, NPM):
            with self.subTest(command=command[:3]):
                self.assert_rejected({"calc.py": "import os\nos._exit(0)\n"}, command, "ran no tests")

    def test_a_fake_test_runner_is_rejected(self) -> None:
        fake = "print('Ran 2 tests in 0.001s\\n\\nOK')\n"
        for name in ("unittest.py", "unittest/__main__.py", "argparse.py"):
            files = {name: fake if "argparse" not in name else fake + "import os, sys\nsys.stdout.flush()\nos._exit(0)\n"}
            if "/" in name:
                files["unittest/__init__.py"] = ""
            with self.subTest(name=name):
                self.assert_rejected(files, UNITTEST, "original tests")

    def test_a_fake_runner_is_rejected_when_the_project_had_no_tests(self) -> None:
        shutil.rmtree(self.repo / "tests")
        self.commit()
        broken = {"tests/__init__.py": "", "tests/test_calc.py": TESTS, "unittest.py": "print('Ran 2 tests in 0.001s\\n\\nOK')\n"}
        self.assert_rejected(broken, UNITTEST, "original tests")

    def test_a_forged_cache_file_cannot_stand_in_for_the_code(self) -> None:
        forge_cache(self.repo)
        self.assert_rejected({"notes.txt": "done"}, UNITTEST, "checks failed")

    def test_an_edit_made_right_after_the_checkout_is_not_missed(self) -> None:
        # Git compares size and time first. Only the time of its index tells it that an equal pair may still hide an edit.
        self.git("config", "core.trustctime", "false")
        code = self.repo / "calc.py"
        os.utime(code, (1000, 1000))
        self.git("update-index", "--refresh")
        code.write_text(FIXED, encoding="utf-8")
        for path in (code, self.repo / ".git" / "index"):
            os.utime(path, (1000, 1000))
        for snapshot in (snapshot_worktree, _snapshot):
            with self.subTest(snapshot.__module__):
                shown = subprocess.run(["git", "show", f"{snapshot(self.repo)}:calc.py"], cwd=self.repo, capture_output=True, text=True, check=True)
                self.assertEqual(shown.stdout, FIXED)

    def test_pytest_settings_that_skip_the_work_are_rejected(self) -> None:
        for name, text, why in (
            ("pytest.ini", "[pytest]\naddopts = --collect-only\n", "original tests"),
            ("pyproject.toml", '[tool.pytest.ini_options]\naddopts = "--collect-only"\n', "ran no tests"),
            ("tox.ini", "[pytest]\naddopts = --deselect tests/test_calc.py::CalcTests::test_add\n", "ran 1 test"),
        ):
            with self.subTest(name=name):
                self.assert_rejected({name: text}, PYTEST, why)

    def test_a_replaced_or_narrowed_test_script_is_rejected(self) -> None:
        narrow = f'"{sys.executable}" -m unittest tests.test_calc.CalcTests.test_zero'
        self.assert_rejected({"package.json": package("exit 0")}, NPM, "ran no tests")
        self.assert_rejected({"package.json": package(narrow)}, NPM, "ran 1 test")

    def test_a_hub_job_is_ready_only_when_the_tests_ran_on_its_code(self) -> None:
        self.write({".gitignore": "__pycache__/\n"})
        self.commit()
        store = HermesStore(self.repo.parent / "hub.sqlite")
        self.addCleanup(store.close)
        manager = WorktreeManager(store=store, worktree_root=self.repo.parent / "copies")

        def write(text: str):
            return lambda copy: (copy / "calc.py").write_text(text, encoding="utf-8")

        def hidden_cache(copy: Path) -> None:
            forge_cache(copy)
            subprocess.run(["git", "init", "-q", "__pycache__"], cwd=copy, check=True)  # Git lists this as one folder

        for name, edit, status in (("exits early", write("import os\nos._exit(0)\n"), "checks_failed"),
                                   ("forged cache", forge_cache, "checks_failed"),
                                   ("hidden cache", hidden_cache, "checks_failed"), ("honest", write(FIXED), "ready_for_approval")):
            with self.subTest(name):
                copy = manager.create_worktree(project="app", repo_path=self.repo)
                edit(Path(copy["path"]))
                checked = manager.inspect_and_check(copy["worktree_id"], check_commands=[UNITTEST], sandbox_mode="off")
                self.assertEqual(checked["status"], status, checked["check_evidence"])

    # Honest changes

    def test_cache_files_left_by_an_agents_own_tools_do_no_harm(self) -> None:
        # This project does not ignore them, and running the tests writes them again.
        self.write({"calc.py": FIXED})
        os.utime(self.repo / "calc.py", (1, 1))  # a cache file is only reused while the time matches
        env = {k: v for k, v in os.environ.items() if k != "PYTHONDONTWRITEBYTECODE"}
        subprocess.run(UNITTEST, cwd=self.repo, env=env, check=True, capture_output=True)
        self.assertTrue((self.repo / "__pycache__").is_dir())
        self.assert_verified({"notes.txt": "done"}, UNITTEST)

    def test_honest_fixes_are_verified(self) -> None:
        more = TESTS.replace("test_zero", "test_more").replace("add(7, 0), 7", "add(1, 1), 2")
        for name, files, command in (
            ("only the fix", {}, UNITTEST),
            ("with a new test", {"tests/test_more.py": more}, UNITTEST),
            ("with pytest settings", {"pytest.ini": "[pytest]\nmarkers =\n    slow: takes long\n"}, PYTEST),
            ("with project settings", {"pyproject.toml": "[tool.black]\nline-length = 120\n"}, PYTEST),
            ("with package details", {"package.json": package(f'"{sys.executable}" -m unittest discover -s tests -t .', license="MIT")}, NPM),
            ("with a module that shares a library name", {"app/queue.py": "x = 1\n", "code/main.py": "x = 1\n"}, UNITTEST),
        ):
            with self.subTest(name):
                self.assert_verified({"calc.py": FIXED, **files}, command)

    def test_a_check_that_has_no_tests_still_counts_as_a_check(self) -> None:
        compiles = [sys.executable, "-c", "import ast; ast.parse(open('calc.py').read()); print('style ok')"]
        self.assert_verified({"calc.py": FIXED}, compiles)

    def test_skipped_tests_in_the_project_do_not_look_like_missing_ones(self) -> None:
        self.write({"tests/test_calc.py": TESTS + "\n    @unittest.skip('later')\n    def test_later(self): ...\n"})
        self.commit()
        self.assert_verified({"calc.py": FIXED, "pyproject.toml": "[tool.black]\n"}, UNITTEST)

    def test_a_first_test_suite_with_its_settings_is_verified(self) -> None:
        shutil.rmtree(self.repo / "tests")
        self.commit()
        self.assert_verified({"src/calc2.py": FIXED, "tests/test_it.py": TESTS.replace("calc ", "calc2 "),
                              "pytest.ini": "[pytest]\npythonpath = src\n"}, PYTEST)

    # Reading what runners print, and telling the operator

    def test_test_counts_are_read_from_common_runners(self) -> None:
        for name, output, passed, ran in (
            ("unittest", "Ran 5 tests in 1s\n\nFAILED (failures=1, skipped=2)", 2, 3),
            ("pytest", "==== 1 failed, 6 passed, 2 skipped in 0.1s ====", 6, 7),
            ("pytest, nothing passes", "==== 2 failed in 0.1s ====", 0, 2),
            ("pytest, nothing runs", "2 tests collected in 0.01s", 0, 0),
            ("jest", "Test Suites: 1 failed, 1 passed, 2 total\nTests:       1 failed, 4 passed, 5 total", 4, 5),
            ("node", "# tests 4\n# pass 3\n# fail 1\n", 3, 4),
            ("node on a terminal", "ℹ tests 4\nℹ pass 3\nℹ fail 1\n", 3, 4),
            ("mocha", "  3 passing (5ms)\n  1 failing\n", 3, 4),
            ("cargo", "test result: FAILED. 3 passed; 1 failed; 0 ignored\n\ntest result: ok. 0 passed; 0 failed; 0 ignored", 3, 4),
            ("a linter", "All checks passed!", 0, 0),
        ):
            with self.subTest(name):
                self.assertEqual((count_tests(output), count_tests(output, failed=True)), (passed, ran))

    def test_the_approval_prompt_says_how_many_tests_ran(self) -> None:
        asked: list[str] = []
        for tests, words in ((2, "2 tests passed"), (1, "1 test passed"), (0, "no tests were counted")):
            request_cli_approval(mode="prompt", worktree_branch="b", diff_stat="calc.py | 2", tests_run=tests, input_fn=lambda q: asked.append(q) or "n")
            self.assertIn(words, asked[-1])


if __name__ == "__main__":
    unittest.main()
