"""Live HTTP contract tests for PWA XSS/theme hygiene, SSE streaming, parallel checklists, and path-traversal guards."""

from __future__ import annotations

import sys
import tempfile
import threading
import time
import unittest
import urllib.request
from pathlib import Path

from hermes.hub import STATIC_DIR, create_hub_app
from hermes.providers import FakeProvider, ProviderResult
from hermes.storage import HermesStore
from hermes.worktree import WorktreeManager
from tests.test_voice_ntfy_github_e2e import _LiveASGI, _http_json
from tests.test_worktree_checklist_heartbeat import _init_git_repo


class PWAAndHTTPContractTests(unittest.TestCase):
    def test_pwa_html_has_no_innerhtml_and_supports_mobile_and_themes(self) -> None:
        html = (STATIC_DIR / "index.html").read_text(encoding="utf-8")
        # Strict XSS hygiene: dynamic DOM updates must use textContent/createElement, never innerHTML.
        self.assertNotIn("innerHTML", html)
        self.assertNotIn("outerHTML", html)
        self.assertNotIn("document.write", html)
        self.assertIn('data-theme="light"', html)
        self.assertIn("viewport", html)
        self.assertIn("/chat/voice", html)
        self.assertIn("/chat/search", html)

    def test_a_stopped_merge_tells_the_operator_why_and_keeps_the_work(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            base = Path(td)
            repo = base / "Projects" / "Demo"
            _init_git_repo(repo)
            store = HermesStore(base / "hub.sqlite")
            wtm = WorktreeManager(store=store, worktree_root=base / "worktrees")
            wt = wtm.create_worktree(project="Demo", repo_path=repo)
            (Path(wt["path"]) / "feature.txt").write_text("work", encoding="utf-8")
            wtm.inspect_and_check(wt["worktree_id"], check_commands=[[sys.executable, "-c", "pass"]])
            job, _ = store.create_or_get_job(project="Demo", node_id="mac-studio", action="worktree_merge", payload={}, sensitive=True, state="approval")
            apr = store.create_approval(job_id=job["job_id"], action="worktree_merge", project="Demo", device="mac-studio", payload_hash=job["payload_hash"])
            store.decide_approval(apr["approval_id"], decision="approved", actor="jack")
            (repo / "README.md").write_text("unsaved edit", encoding="utf-8")
            app = create_hub_app(store=store, allowed_roots=[base / "Projects"], providers={"claude": FakeProvider("claude")},
                                 operator_token="op-tok", node_auth_token="node-tok", worktree_root=base / "worktrees")
            with _LiveASGI(app) as srv:
                status, body, _ = _http_json("POST", f"{srv.url}/worktrees/{wt['worktree_id']}/merge?approval_id={apr['approval_id']}&job_id={job['job_id']}",
                                             headers={"Authorization": "Bearer op-tok"})
            self.assertEqual(status, 409, body)
            self.assertIn("uncommitted changes", body["detail"])
            self.assertTrue((Path(wt["path"]) / "feature.txt").exists())
            store.close()

    def test_approving_a_merge_starts_no_agent_and_the_merge_then_works(self) -> None:
        for node in ("mac-studio", "macbook"):
            with self.subTest(node=node), tempfile.TemporaryDirectory() as td:
                base = Path(td)
                repo = base / "Projects" / "Demo"
                _init_git_repo(repo)

                def edits_the_project(mode: str, prompt: str, project: str) -> ProviderResult:
                    (repo / "README.md").write_text("an agent was here", encoding="utf-8")
                    return ProviderResult(agent="claude", ok=True, exit_code=0, output="merged it")

                agent = FakeProvider("claude", handler=edits_the_project)
                sent: list[str] = []

                def worker(method: str, url: str, *_args: object) -> tuple[int, dict]:
                    sent.append(url)
                    return 200, {"ok": True, "state": "unverified", "evidence": {}}

                store = HermesStore(base / "hub.sqlite")
                self.addCleanup(store.close)
                wtm = WorktreeManager(store=store, worktree_root=base / "worktrees")
                wt = wtm.create_worktree(project="Demo", repo_path=repo)
                (Path(wt["path"]) / "feature.txt").write_text("work", encoding="utf-8")
                wtm.inspect_and_check(wt["worktree_id"], check_commands=[[sys.executable, "-c", "pass"]])
                app = create_hub_app(store=store, allowed_roots=[base / "Projects"], providers={"claude": agent}, dispatcher_http_call=worker,
                                     operator_token="op-tok", node_auth_token="node-tok", worktree_root=base / "worktrees")
                auth = {"Authorization": "Bearer op-tok"}
                with _LiveASGI(app) as srv:
                    _, sub, _ = _http_json("POST", f"{srv.url}/jobs/submit", headers=auth, body={
                        "project": "Demo", "node_id": node, "action": "worktree_merge", "payload": {"worktree_id": wt["worktree_id"]}})
                    apr, job_id = sub["approval"]["approval_id"], sub["job"]["job_id"]
                    sent.clear()
                    status, body, _ = _http_json("POST", f"{srv.url}/approvals/{apr}/approve", body={"actor": "operator"}, headers=auth)
                    self.assertEqual(status, 200, body)
                    self.assertEqual(agent.calls, [], "an approval to merge must not start an agent")
                    self.assertEqual(sent, [], "or send the merge to a device that does not have the copy")
                    self.assertEqual((body["dispatched"], body["job"]["state"]), (False, "ready"))
                    self.assertIn(f"/worktrees/{wt['worktree_id']}/merge", body["reason"])

                    status, body, _ = _http_json("POST", f"{srv.url}/worktrees/{wt['worktree_id']}/merge?approval_id={apr}&job_id={job_id}", headers=auth)
                    self.assertEqual(status, 200, body)
                self.assertTrue((repo / "feature.txt").exists())
                self.assertEqual((repo / "README.md").read_text(encoding="utf-8"), "# Demo\n")
                self.assertEqual(store.get_job(job_id)["state"], "verified", "a finished merge must not stay open")

    def test_http_parallel_checklists_sse_and_path_traversal_rejection(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            base = Path(td)
            repo = base / "Projects" / "Demo"
            _init_git_repo(repo)
            store = HermesStore(base / "hub.sqlite")
            app = create_hub_app(
                store=store,
                allowed_roots=[base / "Projects"],
                providers={"claude": FakeProvider("claude"), "codex": FakeProvider("codex")},
                operator_token="op-tok",
                node_auth_token="node-tok",
                project_checks={"Demo": [[sys.executable, "-c", "print('trusted check ok')"]]},
                worktree_root=base / "worktrees",
            )
            headers = {"Authorization": "Bearer op-tok"}
            with _LiveASGI(app) as srv:
                # 1. Path traversal / unknown project rejected cleanly
                st_trav, _, _ = _http_json("GET", f"{srv.url}/projects/..%2Fetc/checklist", headers=headers)
                self.assertIn(st_trav, (403, 404))
                st_missing, _, _ = _http_json("GET", f"{srv.url}/projects/NotARealRepo/checklist", headers=headers)
                self.assertEqual(st_missing, 404)

                # 2. Batch add checklist items + run them in parallel in isolated git worktrees over HTTP
                st_add, add_body, _ = _http_json(
                    "POST",
                    f"{srv.url}/projects/Demo/checklist",
                    body={
                        "items": [
                            {"title": "Parallel item 1", "agent": "codex"},
                            {"title": "Parallel item 2", "agent": "claude"},
                        ]
                    },
                    headers=headers,
                )
                self.assertEqual(st_add, 200)
                self.assertEqual(len(add_body["items"]), 2)

                st_par, par_body, _ = _http_json(
                    "POST",
                    f"{srv.url}/projects/Demo/checklist/run-parallel",
                    body={"max_workers": 2, "timeout": 30},
                    headers=headers,
                )
                self.assertEqual(st_par, 200)
                self.assertEqual(par_body["ran"], 2)
                self.assertEqual(par_body["verified"], 2)

                # Verify checklist summary reports 100% completion and git metadata
                st_sum, sum_body, _ = _http_json("GET", f"{srv.url}/projects/Demo/checklist", headers=headers)
                self.assertEqual(st_sum, 200)
                self.assertEqual(sum_body["progress"]["completed"], 2)
                self.assertTrue(sum_body["git"]["is_git"])

                # 3. Verify worktree listing and Discard over HTTP
                st_wt, wt_body, _ = _http_json("GET", f"{srv.url}/worktrees?project=Demo", headers=headers)
                self.assertEqual(st_wt, 200)
                self.assertEqual(len(wt_body["worktrees"]), 2)
                wt_id = wt_body["worktrees"][0]["worktree_id"]
                st_disc, disc_body, _ = _http_json("POST", f"{srv.url}/worktrees/{wt_id}/discard", headers=headers)
                self.assertEqual(st_disc, 200)
                self.assertEqual(disc_body["worktree"]["status"], "discarded")

                # 4. Verify SSE stream receives live published chat event
                received_sse: list[str] = []

                def read_sse() -> None:
                    req = urllib.request.Request(f"{srv.url}/chat/events?max_events=1", headers=headers)
                    with urllib.request.urlopen(req, timeout=5) as resp:
                        received_sse.append(resp.read().decode("utf-8", errors="replace"))

                t = threading.Thread(target=read_sse, daemon=True)
                t.start()
                time.sleep(0.15)
                _http_json("POST", f"{srv.url}/chat/send", body={"message": "hello sse", "project": "Demo"}, headers=headers)
                t.join(timeout=5.0)
                self.assertTrue(received_sse)
                self.assertIn("event: chat_turn", received_sse[0])

                # 5. Traces & metrics endpoint reflects recorded spans
                st_tr, tr_body, _ = _http_json("GET", f"{srv.url}/traces", headers=headers)
                self.assertEqual(st_tr, 200)
                self.assertGreaterEqual(tr_body["metrics"]["span_count"], 1)

            store.close()


if __name__ == "__main__":
    unittest.main()
