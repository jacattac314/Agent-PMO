"""Exercise the opt-in plugin handoff planner against real temporary git worktrees."""
import json
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path

from hermes.claude_codex import plan_handoff


class PluginHandoffTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.main = Path(self.tmp.name) / "repo"
        self.main.mkdir()
        self.git(self.main, "init", "-b", "main")
        self.git(self.main, "config", "user.name", "Test")
        self.git(self.main, "config", "user.email", "test@example.invalid")
        (self.main / "a.txt").write_text("base")
        self.git(self.main, "add", ".")
        self.git(self.main, "commit", "-m", "base")
        self.base = self.git(self.main, "rev-parse", "HEAD")
        self.wt = Path(self.tmp.name) / "task"
        self.git(self.main, "worktree", "add", "-b", "hermes/exec-test-a1", str(self.wt))
        (self.wt / "a.txt").write_text("candidate")
        self.git(self.wt, "commit", "-am", "candidate")
        self.head = self.git(self.wt, "rev-parse", "HEAD")

    @staticmethod
    def git(cwd, *args):
        return subprocess.run(["git", *args], cwd=cwd, check=True, capture_output=True, text=True).stdout.strip()

    def plan(self, **kwargs):
        defaults = dict(base_sha=self.base, head_sha=self.head, worker="claude", plugin_ready=True)
        defaults.update(kwargs)
        return plan_handoff(self.wt, **defaults)

    def test_review_pins_base_and_never_dispatches(self):
        p = self.plan(operation="adversarial-review")
        self.assertEqual(p["command"], f"/codex:adversarial-review --base {self.base} --background")
        self.assertEqual(p["head_sha"], self.head)
        self.assertEqual(p["status"], "approval_required")
        self.assertTrue(p["requires_operator_approval"])
        self.assertFalse(p["dispatch_executed"])
        self.assertFalse(p["review_evidence"])
        self.assertEqual(self.git(self.wt, "status", "--porcelain"), "")

    def test_missing_plugin_blocks(self):
        p = self.plan(plugin_ready=False)
        self.assertEqual(p["status"], "blocked")
        self.assertIsNone(p["command"])

    def test_rescue_requires_separate_authorization(self):
        p = self.plan(operation="rescue")
        self.assertTrue(p["requires_write_approval"])
        self.assertTrue(p["requires_retest_and_fresh_review"])
        self.assertIn("--fresh", p["command"])
        self.assertIn(self.head, p["command"])
        self.assertFalse(p["dispatch_executed"])

    def test_self_review_rejected(self):
        with self.assertRaisesRegex(ValueError, "own work"):
            self.plan(worker="codex")

    def test_dirty_worktree_rejected(self):
        (self.wt / "untracked").write_text("new")
        with self.assertRaisesRegex(ValueError, "dirty"):
            self.plan()

    def test_stale_head_rejected(self):
        with self.assertRaisesRegex(ValueError, "HEAD changed"):
            self.plan(head_sha="a" * 40)

    def test_empty_and_unpinned_ranges_rejected(self):
        for kwargs in ({"base_sha": self.head}, {"base_sha": "main"}):
            with self.subTest(kwargs=kwargs), self.assertRaises(ValueError):
                self.plan(**kwargs)

    def test_unknown_operation_refused(self):
        with self.assertRaisesRegex(ValueError, "unsupported"):
            self.plan(operation="transfer")

    def test_primary_checkout_refused(self):
        with self.assertRaisesRegex(ValueError, "isolated"):
            plan_handoff(self.main, worker="claude", base_sha=self.head, head_sha=self.base)

    def test_cli_json_is_only_a_plan(self):
        p = subprocess.run(
            [sys.executable, "-m", "hermes.claude_codex", str(self.wt),
             "--base", self.base, "--head", self.head, "--worker", "claude"],
            capture_output=True, text=True, check=True,
        )
        self.assertEqual(json.loads(p.stdout)["status"], "blocked")


if __name__ == "__main__":
    unittest.main()
