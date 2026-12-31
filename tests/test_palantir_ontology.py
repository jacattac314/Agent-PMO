"""TDD tests for Palantir Operational Ontology, Governed Action Types, Lineage CLI, and Live Ops Console APIs."""

from __future__ import annotations

import io
import json
import socket
import subprocess
import sys
import tempfile
import threading
import time
import unittest
import urllib.error
import urllib.request
from contextlib import redirect_stderr, redirect_stdout
from pathlib import Path

from hermes.cli import main as hermes_main
from hermes.kernel.ontology import OntologyLink, OntologyObject, OntologyStore, record_run_lineage
from hermes.policy.actions import ActionProposal, evaluate_action


def _run_cli(argv: list[str]) -> tuple[int, str, str]:
    out, err = io.StringIO(), io.StringIO()
    with redirect_stdout(out), redirect_stderr(err):
        code = hermes_main(argv)
    return code, out.getvalue(), err.getvalue()


def _free_port() -> int:
    with socket.socket(socket.AF_INET, socket.SOCK_STREAM) as s:
        s.bind(("127.0.0.1", 0))
        return int(s.getsockname()[1])


class PalantirOntologyAndActionsTests(unittest.TestCase):
    def setUp(self) -> None:
        self._tmp = tempfile.TemporaryDirectory(prefix="hermes-ontology-test-")
        self.addCleanup(self._tmp.cleanup)
        self.tmp = Path(self._tmp.name)

    def test_ontology_enforces_typed_objects_referential_links_and_hub_isolation(self) -> None:
        store = OntologyStore(self.tmp / "ontology.jsonl")
        repo = store.put_object(OntologyObject("Repository", "repo:demo", {"name": "demo", "branch": "main"}))
        for idx in (1, 2):
            t = store.put_object(OntologyObject("Task", f"task:run-{idx}", {"title": f"Task {idx}"}))
            w = store.put_object(OntologyObject("Worktree", f"wt:run-{idx}", {"branch": f"b-{idx}"}))
            r = store.put_object(OntologyObject("AgentRun", f"agent-run:run-{idx}", {"agent": "exec"}))
            v = store.put_object(OntologyObject("VerificationVerdict", f"verdict:run-{idx}", {"status": "verified"}))
            store.put_link(OntologyLink("targets", t.object_id, repo.object_id))
            store.put_link(OntologyLink("isolates", t.object_id, w.object_id))
            store.put_link(OntologyLink("executes_in", r.object_id, w.object_id))
            store.put_link(OntologyLink("verifies", v.object_id, r.object_id))

        with self.assertRaises(ValueError):
            store.put_object(OntologyObject("UnknownThing", "x:1", {}))
        with self.assertRaises(ValueError):
            store.put_link(OntologyLink("isolates", "task:run-1", "wt:does-not-exist"))

        reloaded = OntologyStore(self.tmp / "ontology.jsonl")
        g2 = reloaded.lineage("task:run-2")
        self.assertEqual(
            {o["object_id"] for o in g2["objects"]},
            {"repo:demo", "task:run-2", "wt:run-2", "agent-run:run-2", "verdict:run-2"},
        )
        self.assertEqual(len(g2["links"]), 4)

        # Querying the shared Repository hub itself still spans both tasks.
        g_repo = reloaded.lineage("repo:demo")
        self.assertIn("task:run-1", {o["object_id"] for o in g_repo["objects"]})
        self.assertIn("task:run-2", {o["object_id"] for o in g_repo["objects"]})

    def test_governed_action_types_fail_closed_on_agent_unverified_secrets_and_malformed_params(self) -> None:
        d_agent = evaluate_action(
            ActionProposal("ApproveAndMerge", "claude", "wt:run-1", {"verdict_status": "verified", "secret_findings": 0, "approved": True})
        )
        self.assertFalse(d_agent.allowed)
        self.assertIn("agent", d_agent.reason.lower())

        d_rejected = evaluate_action(
            ActionProposal("ApproveAndMerge", "operator", "wt:run-1", {"verdict_status": "rejected", "secret_findings": 0, "approved": True})
        )
        self.assertFalse(d_rejected.allowed)

        d_secret = evaluate_action(
            ActionProposal("ApproveAndMerge", "operator", "wt:run-1", {"verdict_status": "verified", "secret_findings": 1, "approved": True})
        )
        self.assertFalse(d_secret.allowed)

        for bad_sf in ("bad", True, -1, None):
            d_bad = evaluate_action(
                ActionProposal("ApproveAndMerge", "operator", "wt:run-1", {"verdict_status": "verified", "secret_findings": bad_sf, "approved": True})
            )
            self.assertFalse(d_bad.allowed, f"secret_findings={bad_sf!r} must fail closed")

        d_ok = evaluate_action(
            ActionProposal("ApproveAndMerge", "operator", "wt:run-1", {"verdict_status": "verified", "secret_findings": 0, "approved": True})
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
        self.assertEqual(code, 0, out)
        run_data = json.loads(out)
        task_id = f"task:{run_data['task_id']}"

        l_code, l_out, _ = _run_cli(["lineage", task_id, "--ontology", str(ont_path), "--json"])
        self.assertEqual(l_code, 0, l_out)
        graph = json.loads(l_out)
        types = {o["object_type"] for o in graph["objects"]}
        self.assertEqual(
            types,
            {"Repository", "Task", "Worktree", "AgentRun", "VerificationVerdict", "ApprovalAction", "MergedCommit"},
        )
        self.assertEqual(len(graph["links"]), 6)

    def test_live_hub_ontology_runs_and_actions_endpoints_enforce_auth(self) -> None:
        try:
            import uvicorn
            from hermes.hub import create_hub_app
            from hermes.storage import HermesStore
        except ImportError:
            self.skipTest("fastapi/uvicorn not installed")

        ont_path = self.tmp / "hub_ontology.jsonl"
        led_path = self.tmp / "hub_runs.jsonl"
        record_run_lineage(
            ont_path,
            repo_name="demo",
            base_branch="main",
            task_id="run-live1",
            task_title="Live Hub Test",
            wt_branch="hermes/exec-run-live1-a1",
            base_commit="1111111",
            agent_name="claude",
            agent_exit=0,
            sandbox_backend="native-claude",
            verdict_status="verified",
            secret_findings=0,
            problems=[],
            approval_id="apr-live1",
            approved=True,
            approval_actor="operator",
            approval_reason="merged",
            commit_sha="abcdef1234567890",
            merged=True,
        )
        led_path.write_text(json.dumps({"task_id": "run-live1", "status": "merged", "outcome": "verified"}) + "\n", encoding="utf-8")

        token = "test-op-token-123456"
        store = HermesStore(self.tmp / "hub.db")
        app = create_hub_app(
            store=store,
            operator_token=token,
            heartbeat_scheduler_enabled=False,
            ontology_path=ont_path,
            ledger_path=led_path,
        )
        port = _free_port()
        server = uvicorn.Server(uvicorn.Config(app, host="127.0.0.1", port=port, log_level="warning"))
        th = threading.Thread(target=server.run, daemon=True)
        th.start()
        base_url = f"http://127.0.0.1:{port}"
        try:
            for _ in range(40):
                try:
                    with urllib.request.urlopen(f"{base_url}/ops", timeout=1) as r:
                        ops_html = r.read().decode("utf-8")
                        self.assertEqual(r.status, 200)
                        self.assertIn("<h1>Hermes operations</h1>", ops_html)
                        self.assertIn("/api/ontology", ops_html)
                        self.assertIn("/api/runs", ops_html)
                        break
                except Exception:
                    time.sleep(0.05)

            # 1. Unauthenticated requests must fail closed with HTTP 401.
            for path in ("/api/ontology", "/api/ontology/lineage/task:run-live1", "/api/runs"):
                with self.assertRaises(urllib.error.HTTPError) as ctx:
                    urllib.request.urlopen(f"{base_url}{path}", timeout=2)
                self.assertEqual(ctx.exception.code, 401)

            auth_headers = {"Authorization": f"Bearer {token}", "Content-Type": "application/json"}

            # 2. Authenticated GET /api/ontology returns objects + 5 governed action types.
            req = urllib.request.Request(f"{base_url}/api/ontology", headers=auth_headers)
            with urllib.request.urlopen(req, timeout=2) as r:
                snap = json.loads(r.read().decode("utf-8"))
            self.assertEqual(snap["counts"]["Task"], 1)
            self.assertEqual(len(snap["action_types"]), 5)

            # 3. Authenticated GET /api/ontology/lineage/task:run-live1 returns 7 objects, 6 links; unknown -> 404.
            req_l = urllib.request.Request(f"{base_url}/api/ontology/lineage/task:run-live1", headers=auth_headers)
            with urllib.request.urlopen(req_l, timeout=2) as r:
                lin = json.loads(r.read().decode("utf-8"))
            self.assertEqual(len(lin["objects"]), 7)
            self.assertEqual(len(lin["links"]), 6)
            with self.assertRaises(urllib.error.HTTPError) as ctx404:
                urllib.request.urlopen(
                    urllib.request.Request(f"{base_url}/api/ontology/lineage/task:missing", headers=auth_headers), timeout=2
                )
            self.assertEqual(ctx404.exception.code, 404)

            # 4. Authenticated GET /api/runs returns recorded CLI run.
            req_r = urllib.request.Request(f"{base_url}/api/runs", headers=auth_headers)
            with urllib.request.urlopen(req_r, timeout=2) as r:
                runs = json.loads(r.read().decode("utf-8"))
            self.assertEqual(runs["count"], 1)
            self.assertEqual(runs["runs"][0]["task_id"], "run-live1")

            # 5. Authenticated POST /api/actions/evaluate enforces ApproveAndMerge preconditions.
            eval_req = urllib.request.Request(
                f"{base_url}/api/actions/evaluate",
                data=json.dumps(
                    {
                        "action_type": "ApproveAndMerge",
                        "target_id": "wt:run-live1",
                        "params": {"verdict_status": "verified", "secret_findings": 0, "approved": True},
                    }
                ).encode("utf-8"),
                headers=auth_headers,
                method="POST",
            )
            with urllib.request.urlopen(eval_req, timeout=2) as r:
                ev = json.loads(r.read().decode("utf-8"))
            self.assertTrue(ev["allowed"])
            self.assertEqual(ev["risk_tier"], "HIGH")
        finally:
            server.should_exit = True
            th.join(timeout=2)

    def test_ops_console_preserves_contract_and_blueprint_design_tokens(self) -> None:
        html = (Path(__file__).resolve().parents[1] / "hermes" / "static" / "ops.html").read_text(encoding="utf-8")
        self.assertIn("<h1>Hermes operations</h1>", html)
        self.assertIn('<meta name="color-scheme" content="dark light">', html)
        self.assertIn("color-scheme: dark light;", html)
        self.assertIn("--bp-bg-dark: #111418;", html)
        self.assertIn("fetch('/pmo/brief')", html)
        self.assertIn("fetch('/api/ontology')", html)
        self.assertIn("fetch('/api/runs')", html)
        self.assertIn("fetch('/api/actions/evaluate'", html)
        self.assertIn("fetch('/chat/send'", html)
        self.assertIn("fetch('/auth/unlock'", html)
        # Strict XSS hygiene: no innerHTML / outerHTML / document.write
        self.assertNotIn("innerHTML", html)
        self.assertNotIn("outerHTML", html)
        self.assertNotIn("document.write", html)

    def test_ontology_redacts_secrets_survives_corrupt_lines_and_filters_dangling_links(self) -> None:
        ont_path = self.tmp / "resilient.jsonl"
        store = OntologyStore(ont_path)
        secret_tok = "ghp_" + "Z" * 36
        store.put_object(OntologyObject("Repository", "repo:sec", {"name": "sec", "token": secret_tok, "note": f"leaked {secret_tok}"}))
        store.put_object(OntologyObject("Task", "task:1", {"title": f"Fix {secret_tok}"}))
        store.put_link(OntologyLink("targets", "task:1", "repo:sec"))

        # Inject corrupt JSON, non-dict JSON, and a dangling link directly into JSONL.
        with ont_path.open("a", encoding="utf-8") as fh:
            fh.write("{corrupt-json\n")
            fh.write('["not-a-dict"]\n')
            fh.write(json.dumps({"kind": "link", "link_type": "isolates", "source_id": "task:1", "target_id": "wt:missing"}) + "\n")

        raw = ont_path.read_text(encoding="utf-8")
        self.assertNotIn(secret_tok, raw)

        reloaded = OntologyStore(ont_path)
        snap = reloaded.export_snapshot()
        self.assertEqual(snap["corrupt_lines"], 2)
        graph = reloaded.lineage("task:1")
        self.assertEqual({o["object_id"] for o in graph["objects"]}, {"task:1", "repo:sec"})
        self.assertEqual(len(graph["links"]), 1)

    def test_governed_actions_block_agent_actor_variants_missing_secret_findings_and_unsandboxed_agents(self) -> None:
        for actor in ("claude-opus", "codex-runner", "gemini-2", "agent-1", "my-bot", "antigravity-worker", "policy", "system"):
            d = evaluate_action(
                ActionProposal("ApproveAndMerge", actor, "wt:1", {"verdict_status": "verified", "secret_findings": 0, "approved": True})
            )
            self.assertFalse(d.allowed, f"actor={actor} must be denied on ApproveAndMerge")

        # Omitted secret_findings must fail closed.
        d_missing = evaluate_action(ActionProposal("ApproveAndMerge", "operator", "wt:1", {"verdict_status": "verified", "approved": True}))
        self.assertFalse(d_missing.allowed)

        # RunConfinedAgent requires active sandbox.
        d_off = evaluate_action(ActionProposal("RunConfinedAgent", "operator", "wt:1", {"sandbox_mode": "off"}))
        self.assertFalse(d_off.allowed)
        d_strict = evaluate_action(ActionProposal("RunConfinedAgent", "operator", "wt:1", {"sandbox_mode": "strict"}))
        self.assertTrue(d_strict.allowed)

    def test_hub_prevents_verdict_spoofing_hardens_headers_runs_and_external_config_origin(self) -> None:
        try:
            import uvicorn
            from hermes.hub import create_hub_app
            from hermes.storage import HermesStore
        except ImportError:
            self.skipTest("fastapi/uvicorn not installed")

        ont_path = self.tmp / "spoof_ont.jsonl"
        led_path = self.tmp / "spoof_runs.jsonl"
        record_run_lineage(
            ont_path,
            repo_name="demo",
            base_branch="main",
            task_id="run-bad1",
            task_title="Leaked secret run",
            wt_branch="hermes/exec-run-bad1-a1",
            base_commit="2222222",
            agent_name="exec",
            agent_exit=0,
            sandbox_backend="none",
            verdict_status="rejected",
            secret_findings=2,
            problems=["secret scan detected 2 secrets"],
        )
        # Write 1 valid run + 1 corrupt line + 1 non-dict JSON line to runs.jsonl
        led_path.write_text(
            json.dumps({"task_id": "run-bad1", "status": "rejected", "outcome": "failed"}) + "\n"
            + "{not-json\n"
            + '["array-not-dict"]\n',
            encoding="utf-8",
        )

        token = "test-op-token-spoof"
        store = HermesStore(self.tmp / "spoof_hub.db")
        port = _free_port()
        app = create_hub_app(
            store=store,
            operator_token=token,
            allowed_origins=[f"http://127.0.0.1:{port}"],
            heartbeat_scheduler_enabled=False,
            ontology_path=ont_path,
            ledger_path=led_path,
        )
        server = uvicorn.Server(uvicorn.Config(app, host="127.0.0.1", port=port, log_level="warning"))
        th = threading.Thread(target=server.run, daemon=True)
        th.start()
        base_url = f"http://127.0.0.1:{port}"
        try:
            for _ in range(40):
                try:
                    with urllib.request.urlopen(f"{base_url}/ops", timeout=1) as r:
                        self.assertIn("Content-Security-Policy", r.headers)
                        self.assertEqual(r.headers.get("Referrer-Policy"), "no-referrer")
                        break
                except Exception:
                    time.sleep(0.05)

            auth_headers = {"Authorization": f"Bearer {token}", "Content-Type": "application/json"}

            # 1. Forged verdict params against a rejected ontology target MUST be denied!
            req = urllib.request.Request(
                f"{base_url}/api/actions/evaluate",
                data=json.dumps({
                    "action_type": "ApproveAndMerge",
                    "target_id": "wt:run-bad1",
                    "params": {"verdict_status": "verified", "secret_findings": 0, "approved": True},
                }).encode("utf-8"),
                headers=auth_headers,
                method="POST",
            )
            with urllib.request.urlopen(req, timeout=2) as r:
                ev = json.loads(r.read().decode("utf-8"))
            self.assertFalse(ev["allowed"])
            self.assertEqual(ev["authoritative_source"], "verdict:run-bad1")

            # 2. /api/runs ignores corrupt/non-dict lines and reports total_count
            with urllib.request.urlopen(urllib.request.Request(f"{base_url}/api/runs", headers=auth_headers), timeout=2) as r:
                runs = json.loads(r.read().decode("utf-8"))
            self.assertEqual(runs["count"], 1)
            self.assertEqual(runs["total_count"], 1)

            # 3. /mcp/external-config ignores spoofed Host header
            spoof_headers = {"Authorization": f"Bearer {token}", "Host": "evil.example.com"}
            with urllib.request.urlopen(urllib.request.Request(f"{base_url}/mcp/external-config", headers=spoof_headers), timeout=2) as r:
                ext = json.loads(r.read().decode("utf-8"))
            self.assertNotIn("evil.example.com", json.dumps(ext))
        finally:
            server.should_exit = True
            th.join(timeout=2)

    def test_ops_console_interactive_approve_merge_and_discard_end_to_end(self) -> None:
        try:
            import uvicorn
            from hermes.hub import create_hub_app
            from hermes.storage import HermesStore
        except ImportError:
            self.skipTest("fastapi/uvicorn not installed")

        repo = self.tmp / "console_app"
        repo.mkdir()
        (repo / "calc.py").write_text("def add(a, b):\n    return a - b\n", encoding="utf-8")
        (repo / "test_calc.py").write_text(
            "import unittest\nfrom calc import add\nclass T(unittest.TestCase):\n    def test_add(self): self.assertEqual(add(2, 3), 5)\n",
            encoding="utf-8",
        )
        (repo / ".gitignore").write_text(".hermes/\n", encoding="utf-8")
        for args in (["init", "-q", "-b", "main"], ["add", "."], ["commit", "-qm", "init"]):
            subprocess.run(["git", "-c", "user.name=T", "-c", "user.email=t@t", *args], cwd=repo, check=True, capture_output=True)

        ont_path = repo / ".hermes" / "ontology.jsonl"
        led_path = repo / ".hermes" / "runs.jsonl"
        fix = self.tmp / "fix_console.py"
        fix.write_text("from pathlib import Path\nPath('calc.py').write_text('def add(a, b):\\n    return a + b\\n')\n", encoding="utf-8")

        def run_unmerged(title: str) -> dict:
            c, out, _ = _run_cli([
                "run", title, "--repo", str(repo), "--exec", f"{sys.executable} {fix}",
                "--check", f"{sys.executable} -m unittest discover -s . -p test_*.py",
                "--sandbox", "off", "--approve", "no",
                "--ledger", str(led_path), "--ontology", str(ont_path), "--json",
            ])
            self.assertEqual(c, 0, out)
            return json.loads(out)

        r1 = run_unmerged("Deferred fix 1 for console merge")
        r2 = run_unmerged("Deferred fix 2 for console discard")
        self.assertEqual(r1["status"], "verified_unmerged")
        self.assertTrue(r1["branch_preserved"])
        self.assertIn("a - b", (repo / "calc.py").read_text(encoding="utf-8"))

        # Record a rejected verdict to verify approve-merge fails closed with 403.
        record_run_lineage(
            ont_path, repo_name=repo.name, base_branch="main", task_id="run-rej1",
            task_title="Rejected task", wt_branch="hermes/exec-run-rej1-a1", base_commit="1111111",
            agent_name="exec", agent_exit=1, sandbox_backend="none",
            verdict_status="rejected", secret_findings=1, problems=["secret"],
        )

        token = "console-op-token-789"
        port = _free_port()
        app = create_hub_app(
            store=HermesStore(self.tmp / "console_hub.db"),
            allowed_roots=[self.tmp],
            operator_token=token,
            allowed_origins=[f"http://127.0.0.1:{port}"],
            heartbeat_scheduler_enabled=False,
            ontology_path=ont_path,
            ledger_path=led_path,
            repo_path=repo,
        )
        server = uvicorn.Server(uvicorn.Config(app, host="127.0.0.1", port=port, log_level="warning"))
        th = threading.Thread(target=server.run, daemon=True)
        th.start()
        base_url = f"http://127.0.0.1:{port}"
        headers = {"Authorization": f"Bearer {token}", "Content-Type": "application/json"}
        try:
            for _ in range(40):
                try:
                    with urllib.request.urlopen(f"{base_url}/ops", timeout=1) as r:
                        html = r.read().decode("utf-8")
                        self.assertIn("approve-merge", html)
                        self.assertIn("discard", html)
                        break
                except Exception:
                    time.sleep(0.05)

            # 1. GET /api/runs marks both verified_unmerged branches as ready to approve & merge.
            with urllib.request.urlopen(urllib.request.Request(f"{base_url}/api/runs", headers=headers), timeout=2) as r:
                runs_data = json.loads(r.read().decode("utf-8"))
            by_id = {row["task_id"]: row for row in runs_data["runs"]}
            self.assertTrue(by_id[r1["task_id"]]["can_approve_merge"])
            self.assertTrue(by_id[r2["task_id"]]["can_approve_merge"])

            # 2. Rejected verdict cannot be merged via API (403).
            with self.assertRaises(urllib.error.HTTPError) as ctx403:
                urllib.request.urlopen(
                    urllib.request.Request(f"{base_url}/api/runs/run-rej1/approve-merge", data=b"{}", headers=headers, method="POST"),
                    timeout=2,
                )
            self.assertEqual(ctx403.exception.code, 403)

            # 3. Dirty base repo returns 409 and preserves the verified branch.
            (repo / "dirty.tmp").write_text("unsaved", encoding="utf-8")
            with self.assertRaises(urllib.error.HTTPError) as ctx409:
                urllib.request.urlopen(
                    urllib.request.Request(f"{base_url}/api/runs/{r1['task_id']}/approve-merge", data=b"{}", headers=headers, method="POST"),
                    timeout=2,
                )
            self.assertEqual(ctx409.exception.code, 409)
            (repo / "dirty.tmp").unlink()

            # 3b. Switching to an unrelated branch returns 409 and never merges into the wrong branch (Codex P1 #2).
            subprocess.run(["git", "checkout", "-q", "-b", "other-feature"], cwd=repo, check=True, capture_output=True)
            with self.assertRaises(urllib.error.HTTPError) as ctx_wrong_br:
                urllib.request.urlopen(
                    urllib.request.Request(f"{base_url}/api/runs/{r1['task_id']}/approve-merge", data=b"{}", headers=headers, method="POST"),
                    timeout=2,
                )
            self.assertEqual(ctx_wrong_br.exception.code, 409)
            self.assertIn("a - b", (repo / "calc.py").read_text(encoding="utf-8"))
            subprocess.run(["git", "checkout", "-q", "main"], cwd=repo, check=True, capture_output=True)
            subprocess.run(["git", "branch", "-q", "-D", "other-feature"], cwd=repo, check=True, capture_output=True)

            # 4. Clean Approve & Merge on the recorded base_branch merges pinned verified_commit into main.
            req_m = urllib.request.Request(f"{base_url}/api/runs/{r1['task_id']}/approve-merge", data=b"{}", headers=headers, method="POST")
            with urllib.request.urlopen(req_m, timeout=5) as r:
                merged_out = json.loads(r.read().decode("utf-8"))
            self.assertTrue(merged_out["ok"])
            self.assertEqual(merged_out["status"], "merged")
            self.assertEqual(merged_out["base_branch"], "main")
            self.assertEqual(merged_out["verified_commit"], r1["verified_commit"])
            self.assertIn("a + b", (repo / "calc.py").read_text(encoding="utf-8"))

            # 4b. Adding an unverified commit to r2's preserved branch must fail closed with 409 (Codex P1 #1).
            subprocess.run(["git", "checkout", "-q", r2["branch"]], cwd=repo, check=True, capture_output=True)
            (repo / "unverified.txt").write_text("sneaky unverified change\n", encoding="utf-8")
            subprocess.run(
                ["git", "-c", "user.name=T", "-c", "user.email=t@t", "add", "unverified.txt"],
                cwd=repo, check=True, capture_output=True,
            )
            subprocess.run(
                ["git", "-c", "user.name=T", "-c", "user.email=t@t", "commit", "-qm", "unverified extra commit"],
                cwd=repo, check=True, capture_output=True,
            )
            subprocess.run(["git", "checkout", "-q", "main"], cwd=repo, check=True, capture_output=True)
            with urllib.request.urlopen(urllib.request.Request(f"{base_url}/api/runs", headers=headers), timeout=2) as r:
                tampered_runs = {row["task_id"]: row for row in json.loads(r.read().decode("utf-8"))["runs"]}
            self.assertFalse(tampered_runs[r2["task_id"]]["branch_tip_matches_verified"])
            self.assertFalse(tampered_runs[r2["task_id"]]["can_approve_merge"])
            with self.assertRaises(urllib.error.HTTPError) as ctx_tampered:
                urllib.request.urlopen(
                    urllib.request.Request(f"{base_url}/api/runs/{r2['task_id']}/approve-merge", data=b"{}", headers=headers, method="POST"),
                    timeout=2,
                )
            self.assertEqual(ctx_tampered.exception.code, 409)
            self.assertFalse((repo / "unverified.txt").exists())

            # 5. Discard deletes r2's branch and updates ontology + ledger.
            req_d = urllib.request.Request(f"{base_url}/api/runs/{r2['task_id']}/discard", data=b"{}", headers=headers, method="POST")
            with urllib.request.urlopen(req_d, timeout=5) as r:
                disc_out = json.loads(r.read().decode("utf-8"))
            self.assertTrue(disc_out["ok"])
            self.assertEqual(disc_out["status"], "discarded")
            self.assertTrue(disc_out["deleted"])

            # 5b. Discarding an already-merged run returns 409; discarding an already-discarded run returns 404.
            with self.assertRaises(urllib.error.HTTPError) as ctx_dm:
                urllib.request.urlopen(
                    urllib.request.Request(f"{base_url}/api/runs/{r1['task_id']}/discard", data=b"{}", headers=headers, method="POST"),
                    timeout=2,
                )
            self.assertEqual(ctx_dm.exception.code, 409)
            with self.assertRaises(urllib.error.HTTPError) as ctx_dd:
                urllib.request.urlopen(
                    urllib.request.Request(f"{base_url}/api/runs/{r2['task_id']}/discard", data=b"{}", headers=headers, method="POST"),
                    timeout=2,
                )
            self.assertEqual(ctx_dd.exception.code, 404)

            # 6. Neither r1 nor r2 is pending anymore in /api/runs.
            with urllib.request.urlopen(urllib.request.Request(f"{base_url}/api/runs", headers=headers), timeout=2) as r:
                after = json.loads(r.read().decode("utf-8"))
            self.assertFalse(any(row["can_approve_merge"] for row in after["runs"]))
        finally:
            server.should_exit = True
            th.join(timeout=2)

    def test_concurrent_approve_merge_serializes_without_duplicate_merges(self) -> None:
        try:
            import concurrent.futures
            import uvicorn
            from hermes.hub import create_hub_app
            from hermes.storage import HermesStore
        except ImportError:
            self.skipTest("fastapi/uvicorn not installed")

        repo = self.tmp / "race_app"
        repo.mkdir()
        (repo / "val.py").write_text("X = 1\n", encoding="utf-8")
        (repo / ".gitignore").write_text(".hermes/\n", encoding="utf-8")
        for args in (["init", "-q", "-b", "main"], ["add", "."], ["commit", "-qm", "init"]):
            subprocess.run(["git", "-c", "user.name=T", "-c", "user.email=t@t", *args], cwd=repo, check=True, capture_output=True)
        base_sha = subprocess.run(["git", "rev-parse", "HEAD"], cwd=repo, check=True, capture_output=True, text=True).stdout.strip()
        subprocess.run(["git", "checkout", "-q", "-b", "hermes/exec-race1-a1"], cwd=repo, check=True, capture_output=True)
        (repo / "val.py").write_text("X = 2\n", encoding="utf-8")
        subprocess.run(["git", "-c", "user.name=T", "-c", "user.email=t@t", "commit", "-qam", "fix"], cwd=repo, check=True, capture_output=True)
        v_sha = subprocess.run(["git", "rev-parse", "HEAD"], cwd=repo, check=True, capture_output=True, text=True).stdout.strip()
        subprocess.run(["git", "checkout", "-q", "main"], cwd=repo, check=True, capture_output=True)

        ont_path = repo / ".hermes" / "ontology.jsonl"
        led_path = repo / ".hermes" / "runs.jsonl"
        record_run_lineage(
            ont_path, repo_name=repo.name, base_branch="main", task_id="race1",
            task_title="Race merge", wt_branch="hermes/exec-race1-a1", base_commit=base_sha,
            agent_name="exec", agent_exit=0, sandbox_backend="none", verdict_status="verified",
            secret_findings=0, problems=[], verified_commit=v_sha,
        )
        led_path.parent.mkdir(parents=True, exist_ok=True)
        led_path.write_text(json.dumps({"task_id": "race1", "status": "verified_unmerged", "branch": "hermes/exec-race1-a1", "verified_commit": v_sha}) + "\n", encoding="utf-8")

        token = "race-op-token"
        port = _free_port()
        app = create_hub_app(
            store=HermesStore(self.tmp / "race_hub.db"),
            allowed_roots=[self.tmp],
            operator_token=token,
            allowed_origins=[f"http://127.0.0.1:{port}"],
            heartbeat_scheduler_enabled=False,
            ontology_path=ont_path,
            ledger_path=led_path,
            repo_path=repo,
        )
        server = uvicorn.Server(uvicorn.Config(app, host="127.0.0.1", port=port, log_level="error"))
        th = threading.Thread(target=server.run, daemon=True)
        th.start()
        base_url = f"http://127.0.0.1:{port}"
        try:
            for _ in range(40):
                try:
                    urllib.request.urlopen(f"{base_url}/ops", timeout=1).read()
                    break
                except Exception:
                    time.sleep(0.05)

            barrier = threading.Barrier(8)
            def hit(_: int) -> int:
                barrier.wait()
                req = urllib.request.Request(
                    f"{base_url}/api/runs/race1/approve-merge",
                    data=b"{}",
                    headers={"Authorization": f"Bearer {token}", "Content-Type": "application/json"},
                    method="POST",
                )
                try:
                    with urllib.request.urlopen(req, timeout=10) as r:
                        return int(r.status)
                except urllib.error.HTTPError as exc:
                    return int(exc.code)

            with concurrent.futures.ThreadPoolExecutor(max_workers=8) as ex:
                codes = list(ex.map(hit, range(8)))
            self.assertEqual(codes.count(200), 1, f"expected exactly 1 successful merge, got {codes}")
            self.assertEqual(codes.count(409), 7, f"expected 7 already-merged 409 responses, got {codes}")
            ont_after = OntologyStore(ont_path)
            self.assertEqual(len(ont_after.list_objects("MergedCommit")), 1)
        finally:
            server.should_exit = True
            th.join(timeout=2)

    def test_snapshot_worktree_captures_same_size_same_mtime_edits(self) -> None:
        import os
        from hermes.kernel.worktree import create_task_worktree, remove_task_worktree, run_git, snapshot_worktree

        repo = self.tmp / "racy_repo"
        repo.mkdir()
        (repo / "calc.py").write_text("def add(a, b):\n    return a - b\n", encoding="utf-8")
        for args in (["init", "-q", "-b", "main"], ["add", "."], ["commit", "-qm", "init"]):
            subprocess.run(["git", "-c", "user.name=T", "-c", "user.email=t@t", *args], cwd=repo, check=True, capture_output=True)

        spec = create_task_worktree(repo, "racy-snap", attempt_no=1)
        try:
            p = spec.worktree_dir / "calc.py"
            st = p.stat()
            # Same 32-byte length and forced-older mtime to reproduce racy-git stat cache aliasing.
            p.write_text("def add(a, b):\n    return a + b\n", encoding="utf-8")
            os.utime(p, ns=(st.st_atime_ns, st.st_mtime_ns))
            sha = snapshot_worktree(spec.worktree_dir)
            diff_stat = run_git(spec.worktree_dir, "diff", "--stat", spec.base_commit, sha).stdout.strip()
            self.assertIn("calc.py", diff_stat)
        finally:
            remove_task_worktree(spec, delete_branch=True)


if __name__ == "__main__":
    unittest.main()
