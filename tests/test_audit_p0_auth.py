"""Regression tests for P0 auth, fail-closed, XSS, confinement, and worker integrity fixes."""

from __future__ import annotations

import io
import json
import os
import tempfile
import typing
import unittest
from pathlib import Path
from unittest import mock

from fastapi.testclient import TestClient

from hermes import hub as hub_module
from hermes import worker as worker_module
from hermes.github_readonly import GitHubReadOnlyClient
from hermes.hub import _discover_root_projects, create_hub_app
from hermes.policy import State
from hermes.providers import FakeProvider, SubscriptionCLIProvider
from hermes.sandbox import CLAUDE_CONFINED, CODEX_CONFINED
from hermes.security import extract_tailscale_identity
from hermes.storage import HermesStore
from hermes.worker import create_worker_app


class SecurityModuleTests(unittest.TestCase):
    def test_extract_tailscale_identity_type_hints_resolve_cleanly(self) -> None:
        hints = typing.get_type_hints(extract_tailscale_identity)
        self.assertIn("headers", hints)
        self.assertIn("return", hints)


class HubP0AuthAndHardeningTests(unittest.TestCase):
    def setUp(self) -> None:
        self._tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self._tmp.cleanup)
        self.base = Path(self._tmp.name)
        self.projects_root = self.base / "Projects"
        (self.projects_root / "Demo").mkdir(parents=True)
        self.store = HermesStore(self.base / "hub.sqlite")
        self.addCleanup(self.store.close)
        self.gh = GitHubReadOnlyClient(
            allowed_repos={"o/r"},
            http_get=lambda url, _h, _t: (
                200,
                json.dumps({"title": "PR", "html_url": "https://github.com/o/r/pull/1", "head": {"sha": "a" * 40}})
                if "/pulls/" in url
                else json.dumps({"check_runs": []}),
            ),
        )

    def _make_hub(self, *, operator_token: str = "op-secret", allow_unauthenticated: bool = False) -> TestClient:
        app = create_hub_app(
            store=self.store,
            allowed_roots=[self.projects_root],
            providers={"claude": FakeProvider("claude"), "codex": FakeProvider("codex")},
            operator_token=operator_token,
            node_auth_token="node-secret",
            allowed_origins=["http://testserver"],
            allow_unauthenticated=allow_unauthenticated,
            github_client=self.gh,
            worktree_root=self.base / "worktrees",
        )
        return TestClient(app)

    def test_all_sensitive_endpoints_require_authentication(self) -> None:
        client = self._make_hub(operator_token="op-secret")
        auth = {"Authorization": "Bearer op-secret"}

        # Publish an event so /chat/events?max_events=1 returns immediately once authenticated.
        client.app.state.events.publish("job_updated", {"id": "j1"})

        protected_gets = [
            "/chat/events?max_events=1",
            "/audit/log",
            "/audit/verify",
            "/traces",
            "/worktrees",
            "/projects/Demo/checklist",
            "/aeil/attempts/job-key-1",
            "/heartbeat/Demo",
            "/nodes",
            "/nodes/mac-studio/health",
            "/github/pr-status?repo=o/r&pr=1",
            "/hermes/readiness",
            "/hermes/instructions",
        ]
        for path in protected_gets:
            with self.subTest(path=path):
                r_unauth = client.get(path)
                self.assertEqual(r_unauth.status_code, 401, f"{path} should reject unauthenticated")
                r_auth = client.get(path, headers=auth)
                self.assertEqual(r_auth.status_code, 200, f"{path} failed with auth: {r_auth.text}")

        # POST /policy/evaluate requires auth and enforces CSRF on disallowed Origin.
        pol_body = {"action": "run_tests", "project": "Demo", "device": "mac-studio"}
        self.assertEqual(client.post("/policy/evaluate", json=pol_body).status_code, 401)
        self.assertEqual(
            client.post("/policy/evaluate", json=pol_body, headers={**auth, "Origin": "https://evil.example"}).status_code,
            403,
        )
        r_pol = client.post("/policy/evaluate", json=pol_body, headers=auth)
        self.assertEqual(r_pol.status_code, 200)
        self.assertEqual(r_pol.json()["decision"], "allow")

        # /chat/health remains accessible unauthenticated for health probes.
        self.assertEqual(client.get("/chat/health").status_code, 200)

    def test_hub_fail_closed_when_operator_token_missing(self) -> None:
        with mock.patch.dict(os.environ, {}, clear=False):
            os.environ.pop("HERMES_ACCESS_TOKEN", None)
            client = self._make_hub(operator_token="", allow_unauthenticated=False)
            self.assertEqual(client.get("/audit/log").status_code, 503)
            self.assertEqual(client.get("/nodes").status_code, 503)
            self.assertEqual(client.post("/policy/evaluate", json={"action": "run_tests", "project": "Demo"}).status_code, 503)
            self.assertEqual(client.post("/auth/unlock", json={"token": "anything"}).status_code, 503)

    def test_hub_allow_unauthenticated_still_blocks_disallowed_origin(self) -> None:
        client = self._make_hub(operator_token="", allow_unauthenticated=True)
        self.assertEqual(client.get("/audit/log").status_code, 200)
        r_bad_origin = client.post(
            "/policy/evaluate",
            json={"action": "run_tests", "project": "Demo", "device": "mac-studio"},
            headers={"Origin": "https://evil.example"},
        )
        self.assertEqual(r_bad_origin.status_code, 403)
        r_good_origin = client.post(
            "/policy/evaluate",
            json={"action": "run_tests", "project": "Demo", "device": "mac-studio"},
            headers={"Origin": "http://testserver"},
        )
        self.assertEqual(r_good_origin.status_code, 200)

    def test_hub_main_fails_closed_and_parses_csv_env_and_missing_roots(self) -> None:
        stderr = io.StringIO()
        env = {k: v for k, v in os.environ.items() if k != "HERMES_ACCESS_TOKEN"}
        with mock.patch.dict(os.environ, env, clear=True), mock.patch("sys.stderr", stderr):
            with self.assertRaises(SystemExit) as cm:
                hub_module.main(["--port", "8765"])
        self.assertNotEqual(cm.exception.code, 0)
        self.assertIn("HERMES_ACCESS_TOKEN", stderr.getvalue())

        # With --allow-insecure-no-auth, CSV roots and HERMES_ALLOWED_ORIGINS are split and forwarded.
        root_a = self.base / "RootA"
        root_b = self.base / "RootB"
        missing_root = self.base / "DoesNotExist"
        (root_a / "Proj1").mkdir(parents=True)
        (root_b / "Proj2").mkdir(parents=True)
        captured: dict[str, object] = {}

        def fake_create_hub_app(**kwargs):
            captured.update(kwargs)
            fake_app = mock.MagicMock()
            return fake_app

        env_ok = {
            **env,
            "ALLOWED_PROJECT_ROOTS": f"{root_a}, {root_b}, {missing_root}",
            "HERMES_ALLOWED_ORIGINS": "https://hub.example.com, https://ops.example.com",
        }
        with (
            mock.patch.dict(os.environ, env_ok, clear=True),
            mock.patch.object(hub_module, "create_hub_app", side_effect=fake_create_hub_app),
            mock.patch.object(hub_module, "load_config", return_value=None),
            mock.patch("uvicorn.run"),
        ):
            hub_module.main(["--port", "8765", "--db", ":memory:", "--allow-insecure-no-auth"])

        self.assertEqual(captured["allowed_roots"], [str(root_a), str(root_b), str(missing_root)])
        self.assertTrue(captured["allow_unauthenticated"])
        self.assertIn("https://hub.example.com", captured["allowed_origins"])
        self.assertIn("https://ops.example.com", captured["allowed_origins"])
        self.assertIn("http://127.0.0.1:8765", captured["allowed_origins"])

        # _discover_root_projects gracefully skips missing roots instead of crashing.
        discovered = _discover_root_projects([str(root_a), str(missing_root), str(root_b)])
        self.assertEqual([p.name for p in discovered], ["Proj1", "Proj2"])

    def test_preview_escapes_reflected_html_and_sets_security_headers(self) -> None:
        client = self._make_hub(operator_token="op-secret")
        payload = "<img src=x onerror=alert(1)>"
        self.assertEqual(client.get(f"/preview/{payload}").status_code, 401)
        resp = client.get(f"/preview/{payload}", headers={"Authorization": "Bearer op-secret"})
        self.assertEqual(resp.status_code, 200)
        self.assertNotIn("<img", resp.text)
        self.assertIn("&lt;img", resp.text)
        self.assertIn("sandbox", resp.headers.get("content-security-policy", ""))
        self.assertEqual(resp.headers.get("x-content-type-options"), "nosniff")

    def test_pwa_and_ops_include_security_headers(self) -> None:
        client = self._make_hub(operator_token="op-secret")
        for path in ("/", "/chat", "/ops"):
            resp = client.get(path)
            self.assertEqual(resp.status_code, 200, path)
            self.assertEqual(resp.headers.get("x-content-type-options"), "nosniff", path)
            self.assertEqual(resp.headers.get("x-frame-options"), "DENY", path)

    def test_default_hub_providers_use_confined_cli_flags(self) -> None:
        app = create_hub_app(
            store=HermesStore(":memory:"),
            allowed_roots=[self.projects_root],
            operator_token="op-secret",
        )
        provs = app.state.router.providers
        self.assertIsInstance(provs["claude"], SubscriptionCLIProvider)
        self.assertIsInstance(provs["codex"], SubscriptionCLIProvider)
        self.assertEqual(provs["claude"].base_args, ["-p", *CLAUDE_CONFINED])
        self.assertEqual(provs["claude"].plan_args, ["-p", *CLAUDE_CONFINED])
        self.assertEqual(provs["codex"].base_args, ["exec", *CODEX_CONFINED])
        self.assertEqual(provs["codex"].plan_args, ["exec", *CODEX_CONFINED])

    def test_approval_approve_and_deny_prevent_actor_spoofing_and_agent_actors(self) -> None:
        client = self._make_hub(operator_token="op-secret")
        auth = {"Authorization": "Bearer op-secret"}

        # Agent actor cannot unlock an operator session.
        self.assertEqual(client.post("/auth/unlock", json={"token": "op-secret", "actor": "claude"}).status_code, 403)

        # Submit two sensitive jobs requiring approval.
        sub1 = client.post(
            "/jobs/submit",
            json={"project": "Demo", "node_id": "mac-studio", "action": "file_write", "payload": {"k": 1}},
            headers=auth,
        ).json()
        apr1 = sub1["approval"]["approval_id"]

        # Agent actor rejected on both approve and deny.
        self.assertEqual(
            client.post(f"/approvals/{apr1}/approve", json={"actor": "claude"}, headers=auth).status_code,
            403,
        )
        self.assertEqual(
            client.post(f"/approvals/{apr1}/deny", json={"actor": "codex"}, headers=auth).status_code,
            403,
        )

        # Bearer caller attempting to spoof req.actor cannot forge another actor's name in approval record.
        r_apr1 = client.post(
            f"/approvals/{apr1}/approve",
            json={"actor": "spoofed-ceo"},
            headers=auth,
        )
        self.assertEqual(r_apr1.status_code, 200, r_apr1.text)
        self.assertEqual(r_apr1.json()["approval"]["actor"], "bearer-operator")

        # Session cookie caller authenticated as "jack" attempting to spoof req.actor on /deny is bound to "jack".
        sub2 = client.post(
            "/jobs/submit",
            json={"project": "Demo", "node_id": "mac-studio", "action": "file_write", "payload": {"k": 2}},
            headers=auth,
        ).json()
        apr2 = sub2["approval"]["approval_id"]
        r_unlock = client.post("/auth/unlock", json={"token": "op-secret", "actor": "jack"})
        self.assertEqual(r_unlock.status_code, 200)
        r_deny2 = client.post(
            f"/approvals/{apr2}/deny",
            json={"actor": "spoofed-admin", "reason": "nope"},
            headers={"Origin": "http://testserver"},
        )
        self.assertEqual(r_deny2.status_code, 200, r_deny2.text)
        self.assertEqual(r_deny2.json()["approval"]["actor"], "jack")


class WorkerP0HardeningTests(unittest.TestCase):
    def setUp(self) -> None:
        self._tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self._tmp.cleanup)
        self.base = Path(self._tmp.name)
        self.projects_root = self.base / "Projects"
        (self.projects_root / "Demo").mkdir(parents=True)

    def test_worker_rejects_payload_hash_mismatch_without_overwriting(self) -> None:
        store = HermesStore(self.base / "w.sqlite")
        self.addCleanup(store.close)
        app = create_worker_app(
            node_id="worker-1",
            store=store,
            allowed_roots=[self.projects_root],
            providers={"codex": FakeProvider("codex")},
            auth_token="w-tok",
        )
        client = TestClient(app)
        resp = client.post(
            "/jobs/execute",
            headers={"Authorization": "Bearer w-tok"},
            json={
                "job_id": "job-tamper-1",
                "action": "file_write",
                "project": "Demo",
                "payload": {"message": "tampered command"},
                "payload_hash": "0" * 64,
                "approval": {
                    "approval_id": "apr-1",
                    "job_id": "job-tamper-1",
                    "action": "file_write",
                    "project": "Demo",
                    "device": "worker-1",
                    "decision": "approved",
                    "actor": "jack",
                    "payload_hash": "0" * 64,
                    "expires_at": "2099-01-01T00:00:00Z",
                },
            },
        )
        self.assertEqual(resp.status_code, 403)
        self.assertIn("payload_hash mismatch", resp.json()["detail"])
        self.assertEqual(app.state.side_effect_counter, 0)
        stored = store.get_job("job-tamper-1")
        self.assertIsNotNone(stored)
        assert stored is not None
        self.assertEqual(stored["state"], State.DENIED.value)
        self.assertNotEqual(stored["payload_hash"], "0" * 64)

    def test_worker_recovers_running_jobs_on_startup(self) -> None:
        db_path = self.base / "recover.sqlite"
        store1 = HermesStore(db_path)
        job, _ = store1.create_or_get_job(
            job_id="stuck-job",
            idempotency_key="stuck-job",
            project="Demo",
            node_id="worker-1",
            action="chat_read",
            payload={"message": "hi"},
            sensitive=False,
            state=State.RUNNING.value,
        )
        store1.close()

        store2 = HermesStore(db_path)
        self.addCleanup(store2.close)
        create_worker_app(
            node_id="worker-1",
            store=store2,
            allowed_roots=[self.projects_root],
            providers={"codex": FakeProvider("codex")},
            auth_token="w-tok",
        )
        recovered = store2.get_job(job["job_id"])
        self.assertIsNotNone(recovered)
        assert recovered is not None
        self.assertEqual(recovered["state"], State.INTERRUPTED.value)

    def test_worker_unhandled_crash_marks_job_failed_not_running(self) -> None:
        store = HermesStore(":memory:")
        self.addCleanup(store.close)
        app = create_worker_app(
            node_id="worker-1",
            store=store,
            allowed_roots=[self.projects_root],
            providers={"codex": FakeProvider("codex")},
            auth_token="w-tok",
        )
        client = TestClient(app, raise_server_exceptions=False)
        with mock.patch.object(app.state.router, "dispatch_turn", side_effect=RuntimeError("boom crash")):
            resp = client.post(
                "/jobs/execute",
                headers={"Authorization": "Bearer w-tok"},
                json={"job_id": "crash-job", "action": "chat_read", "project": "Demo", "payload": {"message": "go"}},
            )
        self.assertEqual(resp.status_code, 500)
        stored = store.get_job("crash-job")
        self.assertIsNotNone(stored)
        assert stored is not None
        self.assertEqual(stored["state"], State.FAILED.value)
        self.assertIn("boom crash", stored["error"])

    def test_worker_clamps_timeout_and_uses_confined_default_providers(self) -> None:
        # Default providers use CLAUDE_CONFINED and CODEX_CONFINED.
        default_app = create_worker_app(
            node_id="worker-1",
            store=HermesStore(":memory:"),
            allowed_roots=[self.projects_root],
            auth_token="w-tok",
        )
        provs = default_app.state.router.providers
        self.assertIsInstance(provs["claude"], SubscriptionCLIProvider)
        self.assertIsInstance(provs["codex"], SubscriptionCLIProvider)
        self.assertEqual(provs["claude"].base_args, ["-p", *CLAUDE_CONFINED])
        self.assertEqual(provs["codex"].base_args, ["exec", *CODEX_CONFINED])

        # Timeout clamping to [5, 600]
        seen_timeouts: list[int] = []
        app = create_worker_app(
            node_id="worker-1",
            store=HermesStore(":memory:"),
            allowed_roots=[self.projects_root],
            providers={"codex": FakeProvider("codex")},
            auth_token="w-tok",
        )
        orig_dispatch = app.state.router.dispatch_turn

        def spy_dispatch(**kwargs):
            seen_timeouts.append(kwargs["timeout"])
            return orig_dispatch(**kwargs)

        client = TestClient(app)
        with mock.patch.object(app.state.router, "dispatch_turn", side_effect=spy_dispatch):
            for idx, raw_to in enumerate((1, 99999, "invalid")):
                r = client.post(
                    "/jobs/execute",
                    headers={"Authorization": "Bearer w-tok"},
                    json={"job_id": f"to-{idx}", "action": "chat_read", "project": "Demo", "payload": {"message": "hi", "timeout": raw_to}},
                )
                self.assertEqual(r.status_code, 200)
        self.assertEqual(seen_timeouts, [5, 600, 120])

    def test_worker_main_splits_comma_separated_allowed_project_roots(self) -> None:
        root_a = self.base / "WA"
        root_b = self.base / "WB"
        captured: dict[str, object] = {}

        def fake_create_worker_app(**kwargs):
            captured.update(kwargs)
            return mock.MagicMock()

        with (
            mock.patch.dict(os.environ, {"ALLOWED_PROJECT_ROOTS": f"{root_a}, {root_b}"}, clear=False),
            mock.patch.object(worker_module, "create_worker_app", side_effect=fake_create_worker_app),
            mock.patch("uvicorn.run"),
        ):
            worker_module.main(["--db", ":memory:"])

        self.assertEqual(captured["allowed_roots"], [str(root_a), str(root_b)])


if __name__ == "__main__":
    unittest.main()
