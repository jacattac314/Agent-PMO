"""TDD regression suite for Architectural Audit Waves 1, 2, and 3.

Covers:
- Wave 1: /chat/health disclosure minimization, is_agent_or_automation_actor enforcement on
  /auth/unlock & /approvals/*, /auth/unlock rate limiting, disabled public /docs & /openapi.json,
  authenticated /preview/*, OntologyStore threading.Lock, NodeDispatcher URL scheme/size cap,
  and non-predictable in-memory worktree_root.
- Wave 2: Zero hermes.<flat> <-> hermes.execution cycle, cli zero-dep enforcement, no layered->flat
  imports, unified __version__.
- Wave 3: Native Linux bwrap sandbox backend (air-gapped & fs-confined), secret masking,
  .git protection, and gemini provider confinement parity in Hub & Worker.
"""

from __future__ import annotations

import asyncio
import json
import tempfile
import threading
import unittest
from pathlib import Path
from typing import Any
from unittest import mock


def _asgi_call(
    app: Any,
    method: str,
    target: str,
    body: bytes = b"",
    headers: dict[str, str] | None = None,
    client_host: str = "127.0.0.1",
) -> tuple[int, dict[str, Any], dict[str, str]]:
    path, _, qs = target.partition("?")
    hdr_list = [(k.lower().encode("latin-1"), v.encode("latin-1")) for k, v in (headers or {}).items()]
    scope = {
        "type": "http",
        "asgi": {"version": "3.0"},
        "http_version": "1.1",
        "method": method,
        "scheme": "http",
        "path": path,
        "raw_path": path.encode("utf-8"),
        "query_string": qs.encode("utf-8"),
        "headers": hdr_list,
        "client": (client_host, 51234),
        "server": ("127.0.0.1", 8765),
    }
    sent = False

    async def receive() -> dict[str, Any]:
        nonlocal sent
        if not sent:
            sent = True
            return {"type": "http.request", "body": body, "more_body": False}
        return {"type": "http.disconnect"}

    status_code = 500
    resp_headers: dict[str, str] = {}
    chunks: list[bytes] = []

    async def send(msg: dict[str, Any]) -> None:
        nonlocal status_code
        if msg["type"] == "http.response.start":
            status_code = int(msg["status"])
            resp_headers.update({k.decode("latin-1").lower(): v.decode("latin-1") for k, v in msg.get("headers", [])})
        elif msg["type"] == "http.response.body":
            chunks.append(msg.get("body", b""))

    asyncio.run(app(scope, receive, send))
    raw = b"".join(chunks).decode("utf-8", errors="replace")
    parsed = json.loads(raw) if raw.strip().startswith("{") else {"raw": raw}
    return status_code, parsed, resp_headers


def _req_json(
    app: Any,
    method: str,
    target: str,
    payload: dict[str, Any] | None = None,
    *,
    token: str = "",
    client_host: str = "127.0.0.1",
) -> tuple[int, dict[str, Any], dict[str, str]]:
    hdrs: dict[str, str] = {"Content-Type": "application/json"}
    if token:
        hdrs["Authorization"] = f"Bearer {token}"
    raw = json.dumps(payload).encode("utf-8") if payload is not None else b""
    return _asgi_call(app, method, target, raw, hdrs, client_host=client_host)


class Wave1SecurityAndConcurrencyTests(unittest.TestCase):
    def setUp(self) -> None:
        self._td = tempfile.TemporaryDirectory()
        self.tmp = Path(self._td.name)
        self.ws = self.tmp / "projects"
        (self.ws / "Demo").mkdir(parents=True)

    def tearDown(self) -> None:
        self._td.cleanup()

    def _make_app(self, *, token: str = "wave1-op-secret-999", expose_docs: bool = False) -> Any:
        from hermes.hub import create_hub_app
        from hermes.providers import FakeProvider
        from hermes.storage import HermesStore

        return create_hub_app(
            store=HermesStore(":memory:"),
            allowed_roots=[self.ws],
            providers={"claude": FakeProvider("claude")},
            operator_token=token,
            heartbeat_scheduler_enabled=False,
            expose_openapi_docs=expose_docs,
        )

    def test_chat_health_hides_topology_when_unauthenticated_and_returns_full_when_authenticated(self) -> None:
        tok = "wave1-op-secret-999"
        app = self._make_app(token=tok)

        st_pub, body_pub, _ = _asgi_call(app, "GET", "/chat/health")
        self.assertEqual(st_pub, 200)
        self.assertTrue(body_pub.get("ok"))
        self.assertTrue(body_pub.get("auth_required"))
        for sensitive in ("allowed_project_roots", "projects", "nodes", "agents", "mcp_tools", "history_count"):
            self.assertNotIn(sensitive, body_pub, f"unauthenticated /chat/health leaked {sensitive}")

        st_auth, body_auth, _ = _req_json(app, "GET", "/chat/health", token=tok)
        self.assertEqual(st_auth, 200)
        self.assertIn("projects", body_auth)
        self.assertIn("sandbox", body_auth)
        self.assertIn("mcp_tools", body_auth)

    def test_automation_actors_rejected_on_unlock_and_approvals(self) -> None:
        tok = "wave1-op-secret-999"
        app = self._make_app(token=tok)

        for bot_actor in ("claude-bot", "codex-agent", "github-actions[bot]", "antigravity", "ci-runner"):
            st, _, _ = _req_json(app, "POST", "/auth/unlock", {"token": tok, "actor": bot_actor})
            self.assertEqual(st, 403, f"expected 403 for unlock actor={bot_actor}")

        st_sub, sub, _ = _req_json(
            app,
            "POST",
            "/jobs/submit",
            {"project": "Demo", "node_id": "mac-studio", "action": "file_write", "payload": {"k": 1}},
            token=tok,
        )
        self.assertEqual(st_sub, 200, sub)
        apr_id = sub["approval"]["approval_id"]

        for bot_actor in ("claude-bot", "github-actions[bot]", "codex-ci"):
            st_a, _, _ = _req_json(app, "POST", f"/approvals/{apr_id}/approve", {"actor": bot_actor}, token=tok)
            self.assertEqual(st_a, 403, f"expected 403 on approve for {bot_actor}")
            st_d, _, _ = _req_json(app, "POST", f"/approvals/{apr_id}/deny", {"actor": bot_actor}, token=tok)
            self.assertEqual(st_d, 403, f"expected 403 on deny for {bot_actor}")

    def test_auth_unlock_rate_limits_repeated_failures(self) -> None:
        tok = "wave1-op-secret-999"
        app = self._make_app(token=tok)

        for _ in range(10):
            st, _, _ = _req_json(app, "POST", "/auth/unlock", {"token": "wrong-token"}, client_host="10.0.0.42")
            self.assertEqual(st, 401)
        st_limited, _, hdrs = _req_json(app, "POST", "/auth/unlock", {"token": tok}, client_host="10.0.0.42")
        self.assertEqual(st_limited, 429)
        self.assertIn("retry-after", hdrs)
        # Different client IP is not blocked
        st_other, _, _ = _req_json(app, "POST", "/auth/unlock", {"token": tok}, client_host="10.0.0.43")
        self.assertEqual(st_other, 200)

    def test_public_docs_disabled_by_default_and_preview_requires_auth(self) -> None:
        tok = "wave1-op-secret-999"
        app = self._make_app(token=tok, expose_docs=False)

        for path in ("/docs", "/redoc", "/openapi.json"):
            st, _, _ = _asgi_call(app, "GET", path)
            self.assertEqual(st, 404, f"{path} should be disabled by default")

        st_prev_unauth, _, _ = _asgi_call(app, "GET", "/preview/demo.html")
        self.assertEqual(st_prev_unauth, 401)

        st_prev_ok, body_ok, hdrs = _req_json(app, "GET", "/preview/%3Cimg%20src=x%3E", token=tok)
        self.assertEqual(st_prev_ok, 200)
        self.assertNotIn("<img", body_ok["raw"])
        self.assertIn("sandbox", hdrs.get("content-security-policy", ""))

        # Opt-in debug docs still work when requested
        app_docs = self._make_app(token=tok, expose_docs=True)
        st_oa, _, _ = _asgi_call(app_docs, "GET", "/openapi.json")
        self.assertEqual(st_oa, 200)

    def test_in_memory_hub_uses_isolated_temp_worktree_root(self) -> None:
        app = self._make_app()
        self.assertNotEqual(str(app.state.worktrees.worktree_root), "/tmp/hermes-worktrees")

    def test_ontology_store_is_thread_safe_under_concurrent_writes(self) -> None:
        from hermes.kernel.ontology import OntologyObject, OntologyStore

        ont_path = self.tmp / "concurrent_ontology.jsonl"
        errors: list[Exception] = []

        def worker(idx: int) -> None:
            try:
                store = OntologyStore(ont_path)
                for j in range(15):
                    oid = f"task:t-{idx}-{j}"
                    store.put_object(OntologyObject("Task", oid, {"title": f"Task {idx}-{j}", "task_id": f"t-{idx}-{j}"}))
            except Exception as exc:
                errors.append(exc)

        threads = [threading.Thread(target=worker, args=(i,)) for i in range(6)]
        for t in threads:
            t.start()
        for t in threads:
            t.join()

        self.assertEqual(errors, [])
        reloaded = OntologyStore(ont_path)
        self.assertEqual(reloaded.corrupt_lines, 0)
        self.assertEqual(len(reloaded.export_snapshot()["objects"]), 90)

    def test_node_dispatcher_blocks_non_http_schemes_and_caps_response_size(self) -> None:
        from hermes.dispatcher import NodeDispatcher

        for bad_url in ("file:///etc/passwd", "ftp://example.com/x", "gopher://127.0.0.1:70/", "http:///nohost"):
            with self.assertRaises(ValueError, msg=f"expected ValueError for {bad_url}"):
                NodeDispatcher._default_http_call("GET", bad_url, None, {}, 2)

        class _HugeResp:
            status = 200

            def __enter__(self) -> _HugeResp:
                return self

            def __exit__(self, *_: Any) -> None:
                return None

            def read(self, n: int = -1) -> bytes:
                return b"x" * (n if n > 0 else 5 * 1024 * 1024)

        with mock.patch("hermes.dispatcher._NO_REDIRECT_HTTP_OPENER.open", return_value=_HugeResp()):
            with self.assertRaises(ValueError):
                NodeDispatcher._default_http_call("GET", "http://127.0.0.1:8766/health", None, {}, 2)


class Wave2CycleBoundaryAndVersionTests(unittest.TestCase):
    def test_boundary_checker_enforces_cli_zero_dep_and_blocks_layered_to_flat_imports(self) -> None:
        from tests import test_architecture_boundaries as ab

        self.assertIn("cli", ab.ZERO_DEP_LAYERS)

        v_cli = ab.check_source_violations("import fastapi\n", rel_path="hermes/cli/main.py", layer="cli")
        self.assertTrue(any("forbidden third-party import" in v for v in v_cli), v_cli)

        v_flat = ab.check_source_violations(
            "from hermes.hub import create_hub_app\n", rel_path="hermes/control/registry.py", layer="control"
        )
        self.assertTrue(any("non-layer" in v or "flat" in v for v in v_flat), v_flat)

        v_exec = ab.check_source_violations(
            "from hermes.execution.agents import run_claude_agent\n", rel_path="hermes/adapters/claude.py", layer="adapters"
        )
        self.assertTrue(any("non-layer" in v or "flat" in v for v in v_exec), v_exec)

    def test_full_hermes_package_graph_has_zero_cycles(self) -> None:
        from tests import test_architecture_boundaries as ab

        cycles = ab.find_hermes_package_cycles()
        self.assertEqual(cycles, [], f"Package import cycles detected: {cycles}")

    def test_version_is_unified_across_package_pyproject_hub_and_worker(self) -> None:
        import hermes
        from hermes.hub import create_hub_app
        from hermes.worker import create_worker_app

        self.assertEqual(hermes.__version__, "2.4.0")
        root = Path(__file__).resolve().parents[1]
        pyproj = (root / "pyproject.toml").read_text(encoding="utf-8")
        self.assertIn('version = "2.4.0"', pyproj)

        from hermes.storage import HermesStore

        hub_app = create_hub_app(
            store=HermesStore(":memory:"),
            operator_token="v-check-tok",
            allowed_roots=[root],
            heartbeat_scheduler_enabled=False,
        )
        worker_app = create_worker_app(node_id="w1", allowed_roots=[root], auth_token="v-check-tok")
        self.assertEqual(hub_app.version, "2.4.0")
        self.assertEqual(worker_app.version, "2.4.0")


class Wave3BwrapSandboxAndGeminiParityTests(unittest.TestCase):
    def test_detect_sandbox_runtime_prefers_srt_then_seatbelt_then_bwrap(self) -> None:
        from hermes.kernel.sandbox import detect_sandbox_runtime

        linux_bwrap_only = detect_sandbox_runtime(
            which_fn=lambda name: "/usr/bin/bwrap" if name == "bwrap" else None,
            system_name="Linux",
        )
        self.assertEqual(linux_bwrap_only["preferred"], "bwrap")
        self.assertTrue(linux_bwrap_only["bwrap_available"])
        self.assertFalse(linux_bwrap_only["srt_available"])

        linux_both = detect_sandbox_runtime(
            which_fn=lambda name: f"/usr/bin/{name}" if name in ("srt", "bwrap") else None,
            system_name="Linux",
        )
        self.assertEqual(linux_both["preferred"], "srt")

        linux_none = detect_sandbox_runtime(which_fn=lambda _: None, system_name="Linux")
        self.assertEqual(linux_none["preferred"], "none")

    def test_bwrap_wraps_airgapped_command_masks_secrets_protects_git_and_handles_strict(self) -> None:
        from hermes.kernel.sandbox import SandboxPolicy, SandboxUnavailableError, wrap_command

        with tempfile.TemporaryDirectory() as td:
            root = Path(td)
            wt = root / "wt"
            (wt / ".git").mkdir(parents=True)
            (wt / "sub").mkdir(parents=True)
            env_file = wt / ".env"
            env_file.write_text("SECRET=123\n", encoding="utf-8")
            sub_env = wt / "sub" / ".env.local"
            sub_env.write_text("TOKEN=abc\n", encoding="utf-8")
            secret_dir = root / "fake_ssh"
            secret_dir.mkdir()
            secret_file = root / "fake_token"
            secret_file.write_text("tok\n", encoding="utf-8")

            policy = SandboxPolicy(
                worktree_path=wt,
                mode="strict",
                allow_network_domains=(),
                deny_read_paths=(str(secret_dir), str(secret_file), "**/.env", "**/.env.*"),
            )
            which_bwrap = lambda name: "/usr/bin/bwrap" if name == "bwrap" else None
            wrapped, backend, cfg_path = wrap_command(
                ["python3", "-m", "unittest"],
                policy,
                which_fn=which_bwrap,
                system_name="Linux",
            )
            self.assertEqual(backend, "bwrap")
            self.assertIsNone(cfg_path)
            self.assertEqual(wrapped[0], "/usr/bin/bwrap")
            self.assertIn("--die-with-parent", wrapped)
            self.assertIn("--unshare-net", wrapped)
            self.assertIn("--ro-bind", wrapped)
            self.assertIn("--bind", wrapped)
            self.assertIn("--tmpfs", wrapped)
            wt_res = str(wt.resolve())
            self.assertIn(wt_res, wrapped)
            # .git protected read-only
            git_idx = [i for i, tok in enumerate(wrapped) if tok == "--ro-bind" and wrapped[i + 1] == f"{wt_res}/.git"]
            self.assertTrue(git_idx, wrapped)
            # secret dir masked with tmpfs, secret file and .env files masked with /dev/null
            tmpfs_targets = [wrapped[i + 1] for i, tok in enumerate(wrapped) if tok == "--tmpfs"]
            self.assertIn(str(secret_dir.resolve()), tmpfs_targets)
            null_targets = [
                wrapped[i + 2]
                for i, tok in enumerate(wrapped)
                if tok == "--ro-bind" and i + 2 < len(wrapped) and wrapped[i + 1] == "/dev/null"
            ]
            self.assertIn(str(secret_file.resolve()), null_targets)
            self.assertIn(str(env_file.resolve()), null_targets)
            self.assertIn(str(sub_env.resolve()), null_targets)
            # Command appears after --
            sep = wrapped.index("--")
            self.assertEqual(wrapped[sep + 1 :], ["python3", "-m", "unittest"])

            # Domain-allowlisted request: best_effort uses bwrap-fs (no --unshare-net); strict fails closed
            net_policy_be = SandboxPolicy(
                worktree_path=wt,
                mode="best_effort",
                allow_network_domains=("generativelanguage.googleapis.com",),
            )
            w_fs, b_fs, _ = wrap_command(["gemini", "-p", "hi"], net_policy_be, which_fn=which_bwrap, system_name="Linux")
            self.assertEqual(b_fs, "bwrap-fs")
            self.assertNotIn("--unshare-net", w_fs)

            net_policy_strict = SandboxPolicy(
                worktree_path=wt,
                mode="strict",
                allow_network_domains=("generativelanguage.googleapis.com",),
            )
            with self.assertRaises(SandboxUnavailableError):
                wrap_command(["gemini", "-p", "hi"], net_policy_strict, which_fn=which_bwrap, system_name="Linux")

    def test_gemini_provider_has_confinement_parity_in_hub_worker_and_runner(self) -> None:
        from hermes.hub import create_hub_app
        from hermes.kernel.sandbox import GEMINI_PROVIDER_DOMAINS, SandboxPolicy
        from hermes.providers import SubscriptionCLIProvider
        from hermes.storage import HermesStore
        from hermes.worker import create_worker_app

        with tempfile.TemporaryDirectory() as td:
            root = Path(td)
            hub_app = create_hub_app(
                store=HermesStore(":memory:"),
                operator_token="tok-123",
                allowed_roots=[root],
                heartbeat_scheduler_enabled=False,
            )
            worker_app = create_worker_app(node_id="w1", allowed_roots=[root], auth_token="tok-123")

            for label, prov in (
                ("hub", hub_app.state.router.providers["gemini"]),
                ("worker", worker_app.state.router.providers["gemini"]),
            ):
                self.assertIsInstance(prov, SubscriptionCLIProvider, label)
                self.assertEqual(prov.base_args, ["-p"], label)
                self.assertEqual(prov.sandbox_domains, GEMINI_PROVIDER_DOMAINS, label)

            captured: dict[str, Any] = {}

            def _fake_runner(argv: list[str], env: dict[str, str], cwd: str, timeout: int, ev: Any, *, sandbox_policy: Any = None) -> tuple[int, str, str]:
                captured["argv"] = argv
                captured["cwd"] = cwd
                captured["sandbox_policy"] = sandbox_policy
                return 0, "ok output", ""

            prov = SubscriptionCLIProvider(
                name="gemini",
                binary="gemini",
                base_args=["-p"],
                sandbox_domains=GEMINI_PROVIDER_DOMAINS,
                runner=_fake_runner,
            )
            res = prov.execute("check status", project="Demo", cwd=str(root))
            self.assertTrue(res.ok, res.error)
            self.assertEqual(captured["argv"][:2], ["gemini", "-p"])
            self.assertIsInstance(captured["sandbox_policy"], SandboxPolicy)
            self.assertEqual(captured["sandbox_policy"].allow_network_domains, GEMINI_PROVIDER_DOMAINS)
            self.assertEqual(captured["sandbox_policy"].worktree_path, root)


class AdversarialReviewHardeningTests(unittest.TestCase):
    def test_python_m_hermes_hub_executes_main_entrypoint(self) -> None:
        import subprocess
        import sys

        proc = subprocess.run(
            [sys.executable, "-m", "hermes.hub", "--help"],
            capture_output=True,
            text=True,
            timeout=15,
            check=False,
        )
        self.assertEqual(proc.returncode, 0, proc.stderr)
        self.assertIn("--ontology", proc.stdout)
        self.assertIn("--port", proc.stdout)

    def test_node_dispatcher_rejects_http_redirect_ssrf(self) -> None:
        from http.server import BaseHTTPRequestHandler, HTTPServer
        from hermes.dispatcher import NodeDispatcher

        secret_hit = {"called": False}

        class _RedirectHandler(BaseHTTPRequestHandler):
            def do_GET(self) -> None:  # noqa: N802
                if self.path == "/secret":
                    secret_hit["called"] = True
                    self.send_response(200)
                    self.end_headers()
                    self.wfile.write(b'{"leaked": true}')
                    return
                self.send_response(302)
                self.send_header("Location", f"http://127.0.0.1:{self.server.server_address[1]}/secret")
                self.end_headers()

            def log_message(self, *_: Any) -> None:
                return None

        srv = HTTPServer(("127.0.0.1", 0), _RedirectHandler)
        port = srv.server_address[1]
        th = threading.Thread(target=srv.handle_request, daemon=True)
        th.start()
        try:
            status, body = NodeDispatcher._default_http_call("GET", f"http://127.0.0.1:{port}/health", None, {}, 5)
            self.assertEqual(status, 302)
            self.assertFalse(secret_hit["called"], "NodeDispatcher followed HTTP 302 redirect!")
            self.assertNotIn("leaked", json.dumps(body))
        finally:
            th.join(timeout=2)
            srv.server_close()

    def test_ontology_store_handles_concurrent_writers_and_snapshot_readers(self) -> None:
        from hermes.kernel.ontology import OntologyLink, OntologyObject, OntologyStore

        with tempfile.TemporaryDirectory() as td:
            store = OntologyStore(Path(td) / "ont.jsonl")
            store.put_object(OntologyObject("Repository", "repo:demo", {"name": "demo"}))
            errors: list[Exception] = []

            def writer(wid: int) -> None:
                try:
                    for i in range(25):
                        oid = f"task:w{wid}-{i}"
                        store.put_object(OntologyObject("Task", oid, {"status": "ok"}))
                        store.put_link(OntologyLink("targets", oid, "repo:demo"))
                except Exception as exc:  # pragma: no cover
                    errors.append(exc)

            def reader() -> None:
                try:
                    for _ in range(40):
                        snap = store.export_snapshot()
                        self.assertIn("objects", snap)
                        _ = store.list_objects("Task")
                        _ = store.lineage("repo:demo")
                except Exception as exc:  # pragma: no cover
                    errors.append(exc)

            threads = [threading.Thread(target=writer, args=(w,)) for w in range(3)] + [
                threading.Thread(target=reader) for _ in range(2)
            ]
            for t in threads:
                t.start()
            for t in threads:
                t.join()

            self.assertEqual(errors, [])
            self.assertEqual(len(store.list_objects("Task")), 75)


if __name__ == "__main__":
    unittest.main()
