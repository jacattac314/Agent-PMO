import json
import subprocess
import sys
import unittest
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]


class LibraryTests(unittest.TestCase):
    def query(self, *terms):
        return json.loads(subprocess.check_output(
            [sys.executable, str(ROOT / "scripts/library.py"), *terms], cwd=ROOT, timeout=15))

    def test_project_memory_and_run_are_discoverable_together(self):
        view = self.query("delegation")
        self.assertIn("task.delegation-benchmark-library", view["topics"])
        self.assertEqual(view["state_id"], json.loads((ROOT / "STATE.json").read_text())["state_id"])
        self.assertIn("delegation-v1", {r["suite"] for r in view["benchmarks"] if "suite" in r})

    def test_role_search_links_to_case_evidence(self):
        result = self.query("atlas", "synthetic")
        run = next(r for r in result["benchmarks"] if r["path"].endswith("delegation-v1/sample/index.json"))
        data = json.loads((ROOT / run["path"]).read_text())
        for side in ("original", "edited"):
            correct = sum(t[side] == t["expected"] for b in data["beats"]
                          for w in b["rows"] for t in w["evidence"])
            self.assertEqual(run["totals"][side], correct)
        self.assertEqual([1], next(w["regressions"] for w in run["workers"] if w["name"] == "Atlas"))
