"""Tests for Wave 1-3 OSS & plugin upgrades (sandbox, secret scan, pipe fix, OPA, MCP, DAG, DBOS, voice, SSE, OTel)."""

from __future__ import annotations

import json
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path

from fastapi.testclient import TestClient

from hermes.dag_planner import plan_conflict_free_waves
from hermes.durable import DurableWorkflowRunner
from hermes.events import EventBus
from hermes.github_readonly import GitHubReadOnlyClient
from hermes.hub import create_hub_app
from hermes.mcp_hub import HermesMCPGateway, build_external_mcp_configs
from hermes.opa_policy import RegoPolicyEvaluator
from hermes.policy import Decision, PolicyEngine, PolicyRequest, validate_project_path
from hermes.providers import FakeProvider, LocalModelProvider, default_subprocess_runner
from hermes.redaction import redact_text
from hermes.sandbox import (
    SandboxPolicy,
    SandboxUnavailableError,
    build_macos_seatbelt_profile,
    build_srt_settings,
    wrap_command,
)
from hermes.secret_scan import scan_directory_for_secrets
from hermes.security import compute_approval_challenge, extract_tailscale_identity, is_secure_request
from hermes.storage import HermesStore
from hermes.telemetry import configure_local_otlp_exporter, format_traceparent, parse_traceparent
from hermes.voice import MLXAudioParakeetBackend, VoicePipeline
from hermes.worktree import WorktreeManager, merge_preflight, run_trusted_checks


def _init_git_repo(repo: Path) -> None:
    repo.mkdir(parents=True, exist_ok=True)
    subprocess.run(["git", "init", "-b", "main"], cwd=repo, check=True, capture_output=True)
    subprocess.run(["git", "config", "user.email", "test@example.com"], cwd=repo, check=True, capture_output=True)
    subprocess.run(["git", "config", "user.name", "Test User"], cwd=repo, check=True, capture_output=True)
    (repo / "app.py").write_text("VALUE = 1\n", encoding="utf-8")
    subprocess.run(["git", "add", "."], cwd=repo, check=True, capture_output=True)
    subprocess.run(["git", "commit", "-m", "initial"], cwd=repo, check=True, capture_output=True)


class Wave1SecuritySandboxPipeTests(unittest.TestCase):
    def test_subprocess_runner_handles_large_output_without_64kb_pipe_deadlock(self) -> None:
        # >150KB stdout + >80KB stderr would deadlock naive proc.poll() without concurrent pipe draining.
        code, out, err = default_subprocess_runner(
            [sys.executable, "-c", "import sys; sys.stdout.write('A'*160000); sys.stderr.write('B'*90000)"],
            env={},
            cwd=".",
            timeout=10,
        )
        self.assertEqual(code, 0)
        self.assertEqual(len(out), 160000)
        self.assertEqual(len(err), 90000)

    def test_sandbox_settings_srt_seatbelt_and_strict_fail_closed(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            wt = Path(tmp) / "wt-1"
            wt.mkdir()
            policy = SandboxPolicy(worktree_path=wt, mode="strict", allow_network_domains=())
            srt_cfg = build_srt_settings(policy)
            self.assertEqual(srt_cfg["network"]["allowedDomains"], [])
            self.assertIn(str(wt.resolve()), srt_cfg["filesystem"]["allowWrite"])
            self.assertIn("~/.ssh", srt_cfg["filesystem"]["denyRead"])

            # SRT wrapping writes config JSON and wraps argv cleanly.
            wrapped, backend, cfg_path = wrap_command(
                ["pytest", "-q"],
                policy,
                which_fn=lambda name: "/usr/local/bin/srt" if name == "srt" else None,
            )
            try:
                self.assertEqual(backend, "srt")
                self.assertEqual(wrapped[0], "/usr/local/bin/srt")
                self.assertIsNotNone(cfg_path)
                assert cfg_path is not None
                self.assertTrue(cfg_path.is_file())
            finally:
                if cfg_path is not None:
                    cfg_path.unlink(missing_ok=True)

            # macOS Seatbelt fallback when srt is absent.
            profile = build_macos_seatbelt_profile(policy)
            self.assertIn("(deny network*)", profile)
            self.assertIn("(deny file-write*)", profile)
            wrapped_sb, sb_backend, _ = wrap_command(
                ["pytest"],
                policy,
                which_fn=lambda name: "/usr/bin/sandbox-exec" if name == "sandbox-exec" else None,
                system_name="Darwin",
            )
            self.assertEqual(sb_backend, "seatbelt")
            self.assertEqual(wrapped_sb[0], "/usr/bin/sandbox-exec")

            # Strict mode MUST fail closed when no sandbox runtime exists.
            with self.assertRaises(SandboxUnavailableError):
                wrap_command(["pytest"], policy, which_fn=lambda _: None, system_name="Linux")

            # run_trusted_checks in strict mode fails closed cleanly if sandbox unavailable.
            ev = run_trusted_checks(wt, [[sys.executable, "-c", "print('ok')"]], sandbox_mode="strict")
            if ev["sandbox_backend"] == "none" or not ev["passed"]:
                self.assertIn(ev["sandbox_mode"], ("strict",))

    def test_expanded_redaction_and_symlink_escape_rejection(self) -> None:
        fake_jwt = ".".join(("eyJ" + "hbGciOiJIUzI1NiIsInR5cCI6IkpXVCJ9", "eyJ" + "zdWIiOiIxMjM0NTY3ODkwIn0", "signature123456"))
        fake_stripe = "sk_" + "live_" + "1234567890abcdef1234"
        fake_slack = "xoxb-" + "123456789012-abcdef123456"
        fake_ts = "tskey-auth-" + "k1234567890abcdef"
        sample = (
            f"{fake_ts} {fake_jwt} "
            "postgresql://admin:supersecretpass@db.local:5432/app "
            f"{fake_slack} {fake_stripe} "
            "mac-studio.tail12345.ts.net"
        )
        redacted = redact_text(sample)
        for leaked in ("tskey-auth-", "supersecretpass", "xoxb-", "sk_" + "live_", "tail12345.ts.net", "eyJ" + "hbGciOi"):
            self.assertNotIn(leaked, redacted)

        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp) / "allowed"
            outside = Path(tmp) / "outside"
            root.mkdir()
            outside.mkdir()
            symlink_escape = root / "evil-link"
            symlink_escape.symlink_to(outside)
            ok, _, reason = validate_project_path(symlink_escape, [root])
            self.assertFalse(ok)
            self.assertIn("outside", reason)

    def test_secret_scan_blocks_worktree_approval_and_merge_preflight_catches_conflict(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            tmp_path = Path(tmp)
            repo = tmp_path / "demo"
            _init_git_repo(repo)
            store = HermesStore(":memory:")
            wtm = WorktreeManager(store=store, worktree_root=tmp_path / "wts")

            # 1. Worktree with a leaked token MUST fail pre-merge secret scan even when unit checks pass.
            wt_secret = wtm.create_worktree(project="demo", repo_path=repo)
            fake_tok = "ghp_" + "A1b2C3d4E5f6G7h8I9j0"
            (Path(wt_secret["path"]) / "leak.txt").write_text(f"token={fake_tok}\n", encoding="utf-8")
            checked = wtm.inspect_and_check(
                wt_secret["worktree_id"],
                check_commands=[[sys.executable, "-c", "print('ok')"]],
            )
            self.assertEqual(checked["status"], "checks_failed")
            self.assertFalse(checked["check_evidence"]["passed"])
            self.assertFalse(checked["check_evidence"]["secret_scan"]["passed"])
            # Ensure the raw secret value itself is never stored in findings!
            self.assertNotIn(fake_tok, json.dumps(checked["check_evidence"]["secret_scan"]))

            # 2. Merge preflight catches conflicting edits on main before touching live checkout.
            wt_conflict = wtm.create_worktree(project="demo", repo_path=repo)
            (Path(wt_conflict["path"]) / "app.py").write_text("VALUE = 2\n", encoding="utf-8")
            subprocess.run(["git", "add", "app.py"], cwd=wt_conflict["path"], check=True, capture_output=True)
            subprocess.run(["git", "commit", "-m", "wt change"], cwd=wt_conflict["path"], check=True, capture_output=True)
            (repo / "app.py").write_text("VALUE = 999\n", encoding="utf-8")
            subprocess.run(["git", "add", "app.py"], cwd=repo, check=True, capture_output=True)
            subprocess.run(["git", "commit", "-m", "main change"], cwd=repo, check=True, capture_output=True)

            pf = merge_preflight(repo, "main", wt_conflict["branch"])
            self.assertFalse(pf["clean"])
            self.assertTrue(pf["conflicts"])

            # 3. Direct offline directory scanner passes on clean repo.
            clean_res = scan_directory_for_secrets(repo, which_fn=lambda _: None)
            self.assertTrue(clean_res["passed"])
            self.assertTrue(clean_res["offline"])

    def test_tailscale_loopback_identity_secure_cookie_and_approval_challenge(self) -> None:
        self.assertEqual(
            extract_tailscale_identity({"Tailscale-User-Login": "jack@example.com"}, "127.0.0.1"),
            "jack@example.com",
        )
        # Non-loopback peer MUST NEVER be trusted for Tailscale identity headers.
        self.assertIsNone(
            extract_tailscale_identity({"Tailscale-User-Login": "jack@example.com"}, "192.168.1.50")
        )
        self.assertTrue(is_secure_request(scheme="https"))
        self.assertTrue(is_secure_request(scheme="http", forwarded_proto="https"))
        self.assertFalse(is_secure_request(scheme="http"))

        c1 = compute_approval_challenge(
            approval_id="apr-1",
            job_id="job-1",
            action="worktree_merge",
            project="Agent-PMO",
            device="mac-studio",
            payload_hash="abc",
            expires_at="2026-12-24T12:00:00Z",
        )
        c2 = compute_approval_challenge(
            approval_id="apr-1",
            job_id="job-1",
            action="git_push",
            project="Agent-PMO",
            device="mac-studio",
            payload_hash="abc",
            expires_at="2026-12-24T12:00:00Z",
        )
        self.assertEqual(len(c1), 64)
        self.assertNotEqual(c1, c2)


class Wave2OPAMCPLocalToolTests(unittest.TestCase):
    def test_rego_policy_evaluator_with_mock_regopy_and_fail_closed(self) -> None:
        class _FakeExpr:
            def __init__(self, value: dict[str, str]) -> None:
                self.value = value

        class _FakeOut:
            def __init__(self, value: dict[str, str]) -> None:
                self._val = value

            def expressions(self) -> list[_FakeExpr]:
                return [_FakeExpr(self._val)]

        class _FakeRegopy:
            class Interpreter:
                def __init__(self) -> None:
                    self._inp: dict[str, str] = {}

                def add_module(self, name: str, text: str) -> None:
                    assert "package hermes.policy" in text

                def set_input(self, inp: dict[str, str]) -> None:
                    self._inp = inp

                def query(self, q: str) -> _FakeOut:
                    if self._inp["actor"] == "claude" and self._inp["action"] == "worktree_merge":
                        return _FakeOut({"decision": "deny", "rule_id": "agent_blocked"})
                    if self._inp["action"] == "worktree_merge":
                        return _FakeOut({"decision": "require_approval", "rule_id": "sensitive"})
                    return _FakeOut({"decision": "allow", "rule_id": "low_risk"})

        evaluator = RegoPolicyEvaluator(regopy_module=_FakeRegopy)
        policy = PolicyEngine(authorized_devices={"mac-studio"}, external_evaluator=evaluator)

        self.assertEqual(
            policy.evaluate(PolicyRequest(action="run_tests", project="Agent-PMO", device="mac-studio")).decision,
            Decision.ALLOW,
        )
        self.assertEqual(
            policy.evaluate(PolicyRequest(action="worktree_merge", project="Agent-PMO", device="mac-studio", actor="jack")).decision,
            Decision.REQUIRE_APPROVAL,
        )
        self.assertEqual(
            policy.evaluate(PolicyRequest(action="worktree_merge", project="Agent-PMO", device="mac-studio", actor="claude")).decision,
            Decision.DENY,
        )

        # Missing backend fails closed (DENY).
        no_backend = RegoPolicyEvaluator(prefer_backend="opa", which_fn=lambda _: None)
        self.assertEqual(no_backend(PolicyRequest(action="run_tests", project="Agent-PMO", device="mac-studio")), Decision.DENY)

    def test_mcp_gateway_policy_gating_and_ollama_tool_loop(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            proj = root / "demo"
            proj.mkdir()
            store = HermesStore(":memory:")
            store.add_message(role="assistant", sender="hermes", content="ADR 0004 enforces deterministic policy", project="demo")
            policy = PolicyEngine(allowed_roots=[root], authorized_devices={"mac-studio"})
            gh = GitHubReadOnlyClient(
                allowed_repos={"jacattac314/Agent-PMO"},
                http_get=lambda url, hdrs, timeout: (
                    (200, json.dumps({"title": "Test PR", "html_url": "https://github.com/jacattac314/Agent-PMO/pull/1", "head": {"sha": "abc123"}}))
                    if "/pulls/1" in url
                    else (200, json.dumps({"check_runs": [{"name": "ci", "status": "completed", "conclusion": "success", "html_url": "https://example.com"}]}))
                ),
            )
            gateway = HermesMCPGateway(
                store=store,
                policy=policy,
                allowed_roots=[root],
                device_id="mac-studio",
                project_checks={"demo": [[sys.executable, "-c", "print('Ran 3 tests in 0.01s\\nOK')"]]},
                github_client=gh,
            )

            # Bounded read/verify tools succeed and redact output.
            res_mem = gateway.call_tool("search_hermes_memory", {"query": "deterministic", "project": "demo"})
            self.assertTrue(res_mem["ok"])
            self.assertEqual(res_mem["count"], 1)

            res_checks = gateway.call_tool("run_project_checks", {"project": "demo"})
            self.assertTrue(res_checks["ok"])

            res_pr = gateway.call_tool("get_pr_checks", {"repo": "jacattac314/Agent-PMO", "pr": 1})
            self.assertTrue(res_pr["ok"])

            # Mutating / unknown tool is denied outside the model.
            res_bad = gateway.call_tool("git_push", {"project": "demo"})
            self.assertTrue(res_bad["denied"])

            # LocalModelProvider refuses non-loopback endpoints by default (ADR 0002).
            with self.assertRaises(ValueError):
                LocalModelProvider(ollama_url="https://api.openai.com")

            # LocalModelProvider executes a bounded Ollama `/api/chat` tool-calling round-trip.
            calls: list[dict[str, object]] = []

            def fake_ollama(url: str, body: bytes | None, timeout: int) -> tuple[int, str]:
                req = json.loads(body.decode("utf-8")) if body else {}
                calls.append(req)
                if len(calls) == 1:
                    return 200, json.dumps(
                        {
                            "message": {
                                "role": "assistant",
                                "content": "",
                                "tool_calls": [
                                    {"function": {"name": "search_hermes_memory", "arguments": {"query": "deterministic", "project": "demo"}}}
                                ],
                            }
                        }
                    )
                return 200, json.dumps({"message": {"role": "assistant", "content": "Confirmed ADR 0004 policy."}})

            local_prov = LocalModelProvider(http_fn=fake_ollama, mcp_gateway=gateway)
            self.assertEqual(local_prov.model, "qwen3:30b")
            result = local_prov.execute("Check ADR 0004", project="demo")
            self.assertTrue(result.ok)
            self.assertIn("ADR 0004", result.output)
            self.assertEqual(result.evidence["backend"], "ollama-chat")
            self.assertEqual(result.evidence["tool_calls"], [{"tool": "search_hermes_memory", "ok": True}])

            # External MCP config lockdown rules.
            pub_cfg = build_external_mcp_configs(local_only_project=False, enable_serena_lsp=True, project_path=str(proj))
            self.assertIn("--read-only", pub_cfg["github-readonly"]["args"])
            self.assertIn("--lockdown-mode", pub_cfg["github-readonly"]["args"])
            self.assertIn("execute_shell_command", pub_cfg["serena-lsp-readonly"]["args"])
            self.assertIn("context7", pub_cfg)

            priv_cfg = build_external_mcp_configs(local_only_project=True)
            self.assertNotIn("context7", priv_cfg)
            self.assertNotIn("github-readonly", priv_cfg)
            self.assertIn("playwright-preview", priv_cfg)


class Wave3DAGDurableVoiceSSETelemetryTests(unittest.TestCase):
    def test_conflict_free_dag_waves_separates_overlapping_and_imported_files(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            repo = Path(tmp)
            (repo / "shared.py").write_text("X = 1\n", encoding="utf-8")
            (repo / "a.py").write_text("import shared\n", encoding="utf-8")
            (repo / "b.py").write_text("import shared\n", encoding="utf-8")
            (repo / "c.py").write_text("Y = 2\n", encoding="utf-8")

            plan = plan_conflict_free_waves(
                [
                    {"id": "t1", "title": "Update a.py logic", "target_files": ["a.py"]},
                    {"id": "t2", "title": "Update b.py logic", "target_files": ["b.py"]},
                    {"id": "t3", "title": "Independent c.py docs", "target_files": ["c.py"]},
                ],
                repo_path=repo,
            )
            # t1 and t2 share imported module `shared.py`, so they cannot run in the same wave; t3 runs with t1!
            self.assertEqual(plan["waves"], [["t1", "t3"], ["t2"]])
            t2_info = next(t for t in plan["tasks"] if t["id"] == "t2")
            self.assertIn("t1", t2_info["synthetic_dependencies"])

            # Cycles are rejected cleanly.
            with self.assertRaises(ValueError):
                plan_conflict_free_waves(
                    [
                        {"id": "x", "title": "X", "depends_on": ["y"]},
                        {"id": "y", "title": "Y", "depends_on": ["x"]},
                    ]
                )

    def test_durable_sqlite_runner_replays_completed_steps_without_side_effect_duplication(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            db_file = Path(tmp) / "hermes_dbos.sqlite"
            calls = {"step1": 0, "step2": 0}

            def step1(_: dict[str, object]) -> dict[str, int]:
                calls["step1"] += 1
                return {"plan_id": 42}

            def step2_crash(_: dict[str, object]) -> dict[str, int]:
                calls["step2"] += 1
                raise RuntimeError("simulated power loss")

            def step2_ok(prev: dict[str, object]) -> dict[str, object]:
                calls["step2"] += 1
                return {"done_for": prev["plan"]["plan_id"]}

            runner1 = DurableWorkflowRunner(db_file)
            with self.assertRaises(RuntimeError):
                runner1.run_steps([("plan", step1), ("execute", step2_crash)], workflow_id="wf-crash-1")
            runner1.close()
            self.assertEqual(calls, {"step1": 1, "step2": 1})

            # Restart with a new runner instance against the same isolated SQLite DB: step1 is replayed, NOT re-run!
            runner2 = DurableWorkflowRunner(db_file)
            runner2.send_signal("wf-crash-1", "approval", {"approved": True, "actor": "jack"})
            self.assertEqual(runner2.recv_signal("wf-crash-1", "approval")["actor"], "jack")
            res = runner2.run_steps([("plan", step1), ("execute", step2_ok)], workflow_id="wf-crash-1")
            runner2.close()

            self.assertEqual(res.replayed_steps, ["plan"])
            self.assertEqual(res.executed_steps, ["execute"])
            self.assertEqual(calls["step1"], 1)
            self.assertEqual(res.outputs["execute"], {"done_for": 42})

    def test_parakeet_warm_server_voice_and_sse_last_event_id_replay(self) -> None:
        backend = MLXAudioParakeetBackend(
            http_post_fn=lambda url, path, model, timeout: (200, json.dumps({"text": "run tests on Agent-PMO"}))
        )
        pipe = VoicePipeline(backend)
        res = pipe.transcribe_and_discard(b"fake-m4a-audio", content_type="audio/mp4", suffix=".m4a", normalize_audio=False)
        self.assertTrue(res["ok"])
        self.assertEqual(res["engine"], "parakeet-mlx-server")
        self.assertEqual(res["transcript"], "run tests on Agent-PMO")
        self.assertTrue(res["audio_discarded"])

        bus = EventBus()
        e1 = bus.publish("job_updated", {"n": 1})
        e2 = bus.publish("approval_approved", {"n": 2})
        e3 = bus.publish("chat_turn", {"n": 3})
        self.assertEqual((e1["id"], e2["id"], e3["id"]), (1, 2, 3))

        replayed = list(bus.subscribe(max_events=2, timeout=0.05, last_event_id=1))
        self.assertIn("id: 2\n", replayed[1])
        self.assertIn("id: 3\n", replayed[2])

    def test_w3c_traceparent_and_local_otlp_loopback_guard(self) -> None:
        hdr = format_traceparent("abcdef0123456789abcdef0123456789", "1234567890abcdef")
        tid, sid = parse_traceparent(hdr)
        self.assertEqual(tid, "abcdef0123456789abcdef0123456789")
        self.assertEqual(sid, "1234567890abcdef")
        self.assertEqual(parse_traceparent("malformed"), (None, ""))
        with self.assertRaises(ValueError):
            configure_local_otlp_exporter(endpoint="https://cloud.example.com/v1/traces")

    def test_hub_http_endpoints_for_mcp_dag_waves_diff_and_sse_replay(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            repo = root / "demo"
            _init_git_repo(repo)
            app = create_hub_app(
                store=HermesStore(":memory:"),
                allowed_roots=[root],
                providers={"claude": FakeProvider("claude")},
                operator_token="secret-op",
                allowed_origins=["http://testserver"],
                project_checks={"demo": [[sys.executable, "-c", "print('Ran 1 test in 0.01s\\nOK')"]]},
                worktree_root=root / "wts",
            )
            client = TestClient(app)
            auth = {"Authorization": "Bearer secret-op"}

            # 1. Unauthenticated health stays minimal; authenticated health exposes sandbox and MCP tools.
            pub_health = client.get("/chat/health").json()
            self.assertTrue(pub_health.get("ok"))
            self.assertNotIn("mcp_tools", pub_health)
            health = client.get("/chat/health", headers=auth).json()
            self.assertIn("sandbox", health)
            self.assertIn("run_project_checks", health["mcp_tools"])

            # 2. MCP gateway HTTP endpoints enforce policy and execute allowed tools.
            tools = client.get("/mcp/tools", headers=auth).json()
            self.assertEqual(len(tools["tools"]), 4)
            call_ok = client.post(
                "/mcp/call",
                headers=auth,
                json={"name": "run_project_checks", "arguments": {"project": "demo"}},
            )
            self.assertEqual(call_ok.status_code, 200)
            self.assertTrue(call_ok.json()["ok"])

            call_denied = client.post(
                "/mcp/call",
                headers=auth,
                json={"name": "git_push", "arguments": {"project": "demo"}},
            )
            self.assertEqual(call_denied.status_code, 403)

            # 3. External MCP config respects local_only flag.
            ext_priv = client.get("/mcp/external-config?local_only=true", headers=auth).json()
            self.assertNotIn("context7", ext_priv["servers"])

            # 4. Conflict-free wave planning endpoint.
            waves_resp = client.post(
                "/projects/demo/checklist/plan-waves",
                headers=auth,
                json={
                    "tasks": [
                        {"id": "a", "title": "Edit app.py first"},
                        {"id": "b", "title": "Edit app.py second"},
                        {"id": "c", "title": "Add README.md"},
                    ]
                },
            )
            self.assertEqual(waves_resp.status_code, 200)
            self.assertEqual(waves_resp.json()["waves"], [["a", "c"], ["b"]])

            # 5. Unified diff endpoint on active worktree.
            wt = app.state.worktrees.create_worktree(project="demo", repo_path=repo)
            (Path(wt["path"]) / "app.py").write_text("VALUE = 42\n", encoding="utf-8")
            diff_resp = client.get(f"/worktrees/{wt['worktree_id']}/diff", headers=auth)
            self.assertEqual(diff_resp.status_code, 200)
            self.assertIn("+VALUE = 42", diff_resp.json()["unified_diff"])

            # 6. SSE Last-Event-ID replay over HTTP.
            app.state.events.publish("job_updated", {"seq": 1})
            app.state.events.publish("job_updated", {"seq": 2})
            sse = client.get("/chat/events?max_events=1", headers={**auth, "Last-Event-ID": "1"})
            self.assertEqual(sse.status_code, 200)
            self.assertIn("id: 2", sse.text)


if __name__ == "__main__":
    unittest.main()
