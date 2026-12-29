"""TDD tests for Palantir-style Operational Ontology, Governed Action Types, and Lineage CLI."""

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
from hermes.kernel.ontology import OntologyLink, OntologyObject, OntologyStore
from hermes.policy.actions import ActionProposal, evaluate_action


def _run_cli(argv: list[str]) -> tuple[int, str, str]:
    out, err = io.StringIO(), io.StringIO()
    with redirect_stdout(out), redirect_stderr(err):
        code = hermes_main(argv)
    return code, out.getvalue(), err.getvalue()


class PalantirOntologyAndActionsTests(unittest.TestCase):
    def setUp(self) -> None:
        self._tmp = tempfile.TemporaryDirectory(prefix="hermes-ontology-test-")
        self.addCleanup(self._tmp.cleanup)
        self.tmp = Path(self._tmp.name)

    def test_ontology_enforces_typed_objects_referential_links_and_lineage(self) -> None:
        store = OntologyStore(self.tmp / "ontology.jsonl")
        repo = store.put_object(OntologyObject("Repository", "repo:demo", {"name": "demo", "branch": "main"}))
        task = store.put_object(OntologyObject("Task", "task:run-1", {"title": "Fix bug"}))
        wt = store.put_object(OntologyObject("Worktree", "wt:run-1", {"branch": "hermes/exec-run-1-a1"}))
        verdict = store.put_object(OntologyObject("VerificationVerdict", "verdict:run-1", {"status": "verified", "secret_findings": 0}))

        store.put_link(OntologyLink("targets", task.object_id, repo.object_id))
        store.put_link(OntologyLink("isolates", task.object_id, wt.object_id))
        store.put_link(OntologyLink("verifies", verdict.object_id, wt.object_id))

        # Unknown object type and dangling link must both be rejected.
        with self.assertRaises(ValueError):
            store.put_object(OntologyObject("UnknownThing", "x:1", {}))
        with self.assertRaises(ValueError):
            store.put_link(OntologyLink("isolates", task.object_id, "wt:does-not-exist"))

        # Reload from disk and verify full lineage traversal.
        reloaded = OntologyStore(self.tmp / "ontology.jsonl")
        graph = reloaded.lineage("task:run-1")
        ids = {o["object_id"] for o in graph["objects"]}
        self.assertEqual(ids, {"repo:demo", "task:run-1", "wt:run-1", "verdict:run-1"})
        self.assertEqual(len(graph["links"]), 3)

    def test_governed_action_types_block_agent_self_approval_and_unverified_merges(self) -> None:
        # 1. Agent trying to execute ApproveAndMerge is hard-denied.
        d_agent = evaluate_action(
            ActionProposal(
                action_type="ApproveAndMerge",
                actor="claude",
                target_id="wt:run-1",
                params={"verdict_status": "verified", "secret_findings": 0, "approved": True},
            )
        )
        self.assertFalse(d_agent.allowed)
        self.assertEqual(d_agent.risk_tier, "HIGH")
        self.assertIn("agent", d_agent.reason.lower())

        # 2. Human trying to merge a rejected verdict is hard-denied.
        d_rejected = evaluate_action(
            ActionProposal(
                action_type="ApproveAndMerge",
                actor="operator",
                target_id="wt:run-1",
                params={"verdict_status": "rejected", "secret_findings": 0, "approved": True},
            )
        )
        self.assertFalse(d_rejected.allowed)
        self.assertIn("verified", d_rejected.reason.lower())

        # 3. Human trying to merge with secret findings is hard-denied.
        d_secret = evaluate_action(
            ActionProposal(
                action_type="ApproveAndMerge",
                actor="operator",
                target_id="wt:run-1",
                params={"verdict_status": "verified", "secret_findings": 1, "approved": True},
            )
        )
        self.assertFalse(d_secret.allowed)
        self.assertIn("secret", d_secret.reason.lower())

        # 4. Human with verified verdict, 0 secrets, and explicit approval is allowed.
        d_ok = evaluate_action(
            ActionProposal(
                action_type="ApproveAndMerge",
                actor="operator",
                target_id="wt:run-1",
                params={"verdict_status": "verified", "secret_findings": 0, "approved": True},
            )
        )
        self.assertTrue(d_ok.allowed)
        self.assertEqual(d_ok.risk_tier, "HIGH")

    def test_hermes_run_and_lineage_cli_emit_full_ontology_graph(self) -> None:
        repo = self.tmp / "demo"
        repo.mkdir()
        (repo / "calc.py").write_text("def add(a, b):\n    return a - b\n", encoding="utf-8")
        (repo / "test_calc.py").write_text(
            "import unittest\nfrom calc import add\nclass T(unittest.TestCase):\n    def test_add(self): self.assertEqual(add(2, 3), 5)\n",
            encoding="utf-8",
        )
        for args in (["init", "-q", "-b", "main"], ["add", "."], ["commit", "-qm", "init"]):
            subprocess.run(["git", "-c", "user.name=T", "-c", "user.email=t@t", *args], cwd=repo, check=True, capture_output=True)

        fix = self.tmp / "fix.py"
        fix.write_text("from pathlib import Path\nPath('calc.py').write_text('def add(a, b):\\n    return a + b\\n')\n", encoding="utf-8")
        ont_path = self.tmp / "ontology.jsonl"

        code, out, _ = _run_cli(
            [
                "run",
                "Fix add()",
                "--repo",
                str(repo),
                "--exec",
                f"{sys.executable} {fix}",
                "--check",
                f"{sys.executable} -m unittest discover -s . -p test_*.py",
                "--sandbox",
                "off",
                "--approve",
                "yes",
                "--ontology",
                str(ont_path),
                "--json",
            ]
        )
        self.assertEqual(code, 0)
        run_data = json.loads(out)
        task_id = f"task:{run_data['task_id']}"

        l_code, l_out, _ = _run_cli(["lineage", task_id, "--ontology", str(ont_path), "--json"])
        self.assertEqual(l_code, 0)
        graph = json.loads(l_out)
        types = {o["object_type"] for o in graph["objects"]}
        self.assertEqual(
            types,
            {"Repository", "Task", "Worktree", "AgentRun", "VerificationVerdict", "ApprovalAction", "MergedCommit"},
        )
        self.assertGreaterEqual(len(graph["links"]), 6)

    def test_ops_console_preserves_contract_and_blueprint_design_tokens(self) -> None:
        html = (Path(__file__).resolve().parents[1] / "hermes" / "static" / "ops.html").read_text(encoding="utf-8")
        self.assertIn("<h1>Hermes operations</h1>", html)
        self.assertIn('<meta name="color-scheme" content="dark light">', html)
        self.assertIn("color-scheme: dark light;", html)
        self.assertIn("--bp-bg-dark: #111418;", html)
        self.assertIn("fetch('/pmo/brief')", html)
        self.assertIn("fetch('/chat/send'", html)
        self.assertIn("fetch('/auth/unlock'", html)


if __name__ == "__main__":
    unittest.main()
