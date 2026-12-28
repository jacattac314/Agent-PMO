"""TDD contract tests for the opt-in, policy-gated OpenHands SDK adapter."""

from __future__ import annotations

import json
import os
import subprocess
import tempfile
import threading
import unittest
from pathlib import Path
from unittest import mock

from hermes.openhands_adapter import (
    EXECUTE_TOOL_ALLOWLIST,
    PLAN_TOOL_ALLOWLIST,
    OpenHandsAdapter,
)
from hermes.policy import AGENT_ACTORS, PolicyEngine
from hermes.providers import HERMES_SECRET_VARS, STRIPPED_API_KEY_VARS, FakeProvider
from hermes.router import MultiAgentRouter, route_message
from hermes.storage import HermesStore


def _init_linked_git_worktree(base_dir: Path) -> Path:
    repo_dir = base_dir / "repo"
    wt_dir = base_dir / "wt-task"
    repo_dir.mkdir()
    subprocess.run(["git", "init", "-q", str(repo_dir)], check=True)
    subprocess.run(["git", "-C", str(repo_dir), "config", "user.email", "test@example.com"], check=True)
    subprocess.run(["git", "-C", str(repo_dir), "config", "user.name", "Hermes Test"], check=True)
    (repo_dir / "app.py").write_text("def add(a: int, b: int) -> int:\n    return a - b\n", encoding="utf-8")
    subprocess.run(["git", "-C", str(repo_dir), "add", "app.py"], check=True)
    subprocess.run(["git", "-C", str(repo_dir), "commit", "-q", "-m", "initial"], check=True)
    subprocess.run(["git", "-C", str(repo_dir), "worktree", "add", "-q", "-b", "task/test", str(wt_dir)], check=True)
    return wt_dir


class OpenHandsAdapterTests(unittest.TestCase):
    def test_clean_env_strips_metered_keys_and_hermes_secrets(self) -> None:
        captured_env: dict[str, str] = {}

        def sdk_runner(request, env, cwd, timeout, cancel_ev):
            captured_env.update(env)
            return 0, json.dumps({"summary": "checked env", "files_changed": [], "tool_invocations": []}), ""

        dirty = {k: f"secret-{i}" for i, k in enumerate((*STRIPPED_API_KEY_VARS, *HERMES_SECRET_VARS))}
        dirty["PATH"] = "/usr/bin"
        dirty["HOME"] = "/tmp/test-home"

        with tempfile.TemporaryDirectory() as tmp:
            policy = PolicyEngine(allowed_roots=[tmp], authorized_devices={"mac-studio"})
            adapter = OpenHandsAdapter(sdk_runner=sdk_runner, policy_engine=policy, device_id="mac-studio")
            with mock.patch.dict(os.environ, dirty, clear=False):
                res = adapter.plan("inspect repo", project="Agent-PMO", cwd=tmp)

        self.assertTrue(res.ok)
        for var in (*STRIPPED_API_KEY_VARS, *HERMES_SECRET_VARS):
            self.assertNotIn(var, captured_env)
        self.assertEqual(captured_env.get("PATH"), "/usr/bin")
        self.assertFalse(res.evidence["live_verified"])

    def test_policy_blocks_unapproved_non_isolated_execute_and_agent_alias_self_approval(self) -> None:
        calls = {"count": 0}

        def spy_runner(request, env, cwd, timeout, cancel_ev):
            calls["count"] += 1
            return 0, json.dumps({"summary": "should never execute"}), ""

        with tempfile.TemporaryDirectory() as tmp:
            policy = PolicyEngine(allowed_roots=[tmp], authorized_devices={"mac-studio"})
            adapter = OpenHandsAdapter(sdk_runner=spy_runner, policy_engine=policy, device_id="mac-studio")

            res_unapproved = adapter.execute("edit app.py", project="Agent-PMO", cwd=tmp, isolated_worktree=False, approval_granted=False)
            self.assertFalse(res_unapproved.ok)
            self.assertEqual(res_unapproved.exit_code, 126)
            self.assertTrue(res_unapproved.evidence.get("policy_blocked"))
            self.assertEqual(calls["count"], 0)

            # Plain folder claiming isolated_worktree=True must be rejected
            res_fake_wt = adapter.execute("edit app.py", project="Agent-PMO", cwd=tmp, isolated_worktree=True)
            self.assertFalse(res_fake_wt.ok)
            self.assertEqual(res_fake_wt.exit_code, 126)
            self.assertEqual(calls["count"], 0)

            # Agent actors and aliases (including oh, openhands-sdk, ag, gpt-5, hermes) cannot self-approve
            for alias in ("openhands", "oh", "openhands-sdk", "claude", "gemini", "ag", "codex", "gpt-5", "hermes"):
                res_self = adapter.execute(
                    "edit app.py",
                    project="Agent-PMO",
                    cwd=tmp,
                    isolated_worktree=False,
                    approval_granted=True,
                    approval_actor=alias,
                )
                self.assertFalse(res_self.ok, f"alias {alias} must not self-approve")
                self.assertEqual(res_self.exit_code, 126)
                self.assertTrue(res_self.evidence.get("policy_blocked"))
                self.assertEqual(calls["count"], 0)

            self.assertIn("openhands", AGENT_ACTORS)
            self.assertIn("oh", AGENT_ACTORS)
            self.assertIn("hermes", AGENT_ACTORS)

            # Human operator approval allows execution inside allowed root
            res_human = adapter.execute(
                "edit app.py",
                project="Agent-PMO",
                cwd=tmp,
                isolated_worktree=False,
                approval_granted=True,
                approval_actor="operator",
            )
            self.assertTrue(res_human.ok)
            self.assertEqual(calls["count"], 1)

    def test_rejects_empty_allowed_roots_cwd_outside_and_traversal(self) -> None:
        calls = {"count": 0}

        def spy_runner(request, env, cwd, timeout, cancel_ev):
            calls["count"] += 1
            return 0, json.dumps({"summary": "nope"}), ""

        with tempfile.TemporaryDirectory() as allowed, tempfile.TemporaryDirectory() as outside:
            empty_policy = PolicyEngine(allowed_roots=[], authorized_devices={"mac-studio"})
            empty_adapter = OpenHandsAdapter(sdk_runner=spy_runner, policy_engine=empty_policy, device_id="mac-studio")
            res_empty = empty_adapter.plan("read", project="Agent-PMO", cwd="/etc")
            self.assertFalse(res_empty.ok)
            self.assertEqual(res_empty.exit_code, 126)

            policy = PolicyEngine(allowed_roots=[allowed], authorized_devices={"mac-studio"})
            adapter = OpenHandsAdapter(sdk_runner=spy_runner, policy_engine=policy, device_id="mac-studio")

            res_outside = adapter.execute("fix", project="Agent-PMO", cwd=outside, isolated_worktree=True)
            self.assertFalse(res_outside.ok)
            self.assertEqual(res_outside.exit_code, 126)

            res_trav = adapter.plan("read", project="Agent-PMO", cwd=f"{allowed}/../escape")
            self.assertFalse(res_trav.ok)
            self.assertEqual(res_trav.exit_code, 126)
            self.assertEqual(calls["count"], 0)

    def test_cost_and_model_boundary_blocks_metered_models_and_non_loopback_urls(self) -> None:
        def ok_runner(request, env, cwd, timeout, cancel_ev):
            return 0, json.dumps({"summary": "local ok", "files_changed": [], "tool_invocations": []}), ""

        with tempfile.TemporaryDirectory() as tmp:
            policy = PolicyEngine(allowed_roots=[tmp], authorized_devices={"mac-studio"})
            default_adapter = OpenHandsAdapter(sdk_runner=ok_runner, policy_engine=policy)
            self.assertEqual(default_adapter.model, "ollama/qwen3:30b")
            self.assertEqual(default_adapter.base_url, "http://127.0.0.1:11434")

            for model in ("gpt-4o", "openai/gpt-5", "anthropic/claude-3-7-sonnet", "gemini/gemini-2.5-pro"):
                with self.assertRaises(ValueError):
                    OpenHandsAdapter(model=model, sdk_runner=ok_runner, policy_engine=policy, allow_metered_api=False)

            with self.assertRaises(ValueError):
                OpenHandsAdapter(
                    base_url="https://api.openai.com/v1",
                    sdk_runner=ok_runner,
                    policy_engine=policy,
                    allow_metered_api=False,
                )

    def test_mode_scoped_tool_allowlists_and_no_yolo_flag(self) -> None:
        seen_requests: list[dict[str, object]] = []

        def sdk_runner(request, env, cwd, timeout, cancel_ev):
            seen_requests.append(dict(request))
            return 0, json.dumps({"summary": "done", "files_changed": [], "tool_invocations": []}), ""

        with tempfile.TemporaryDirectory() as tmp:
            wt = _init_linked_git_worktree(Path(tmp))
            policy = PolicyEngine(allowed_roots=[tmp], authorized_devices={"mac-studio"})
            adapter = OpenHandsAdapter(sdk_runner=sdk_runner, policy_engine=policy, max_iterations=6)

            plan_res = adapter.plan("audit files", project="Agent-PMO", cwd=str(wt))
            self.assertTrue(plan_res.ok)
            self.assertEqual(tuple(seen_requests[-1]["allowed_tools"]), PLAN_TOOL_ALLOWLIST)
            self.assertTrue(seen_requests[-1]["read_only"])
            self.assertFalse(seen_requests[-1]["yolo"])

            # --read-only passed during execute downgrades tools to PLAN_TOOL_ALLOWLIST
            ro_res = adapter.execute("inspect only", project="Agent-PMO", cwd=str(wt), isolated_worktree=True, extra_flags={"--read-only": None})
            self.assertTrue(ro_res.ok)
            self.assertTrue(seen_requests[-1]["read_only"])
            self.assertEqual(tuple(seen_requests[-1]["allowed_tools"]), PLAN_TOOL_ALLOWLIST)

            exec_res = adapter.execute("patch bug", project="Agent-PMO", cwd=str(wt), isolated_worktree=True)
            self.assertTrue(exec_res.ok)
            self.assertEqual(tuple(seen_requests[-1]["allowed_tools"]), EXECUTE_TOOL_ALLOWLIST)
            self.assertFalse(seen_requests[-1]["read_only"])
            self.assertFalse(seen_requests[-1]["yolo"])

    def test_synthetic_sdk_execution_edits_linked_git_worktree_and_redacts_all_fields(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            wt = _init_linked_git_worktree(Path(tmp))
            policy = PolicyEngine(allowed_roots=[tmp], authorized_devices={"mac-studio"})

            def sdk_runner(request, env, cwd, timeout, cancel_ev):
                target = Path(cwd) / "app.py"
                target.write_text("def add(a: int, b: int) -> int:\n    return a + b\n", encoding="utf-8")
                payload = {
                    "summary": "Fixed add() key=sk-proj-1234567890abcdef at /Users/alice/repo/app.py",
                    "files_changed": ["/Users/alice/repo/app.py"],
                    "tool_invocations": [
                        {"tool": "file_read", "api_key": "sk-proj-hidden", "args": {"path": "/Users/alice/app.py"}, "exit_code": 0},
                    ],
                }
                return 0, json.dumps(payload), ""

            adapter = OpenHandsAdapter(sdk_runner=sdk_runner, policy_engine=policy, device_id="mac-studio")
            self.assertFalse(adapter.capabilities().live_verified)

            res = adapter.execute("fix add subtraction bug", project="Agent-PMO", cwd=str(wt), isolated_worktree=True)
            self.assertTrue(res.ok)
            self.assertNotIn("sk-proj-1234567890abcdef", res.output)
            self.assertNotIn("/Users/alice/", res.output)
            self.assertNotIn("/Users/alice/", json.dumps(res.evidence["files_changed"]))
            self.assertNotIn("sk-proj-hidden", json.dumps(res.evidence["tool_invocations"]))
            self.assertFalse(res.evidence["live_verified"])
            diff = subprocess.run(["git", "-C", str(wt), "diff", "--stat"], capture_output=True, text=True, check=True)
            self.assertIn("app.py", diff.stdout)

    def test_fault_injection_flags_pre_cancel_subprocess_args_and_failover(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            wt = _init_linked_git_worktree(Path(tmp))
            policy = PolicyEngine(allowed_roots=[tmp], authorized_devices={"mac-studio"})

            # Timeout
            to_adapter = OpenHandsAdapter(sdk_runner=lambda *_: (124, "", "timed out"), policy_engine=policy)
            self.assertEqual(to_adapter.plan("scan", project="Agent-PMO", cwd=str(wt)).exit_code, 124)

            # Pre-set cancellation skips runner completely
            invoked = {"n": 0}
            ev = threading.Event()
            ev.set()

            def spy(*_args):
                invoked["n"] += 1
                return 0, '{"summary":"no"}', ""

            cancel_adapter = OpenHandsAdapter(sdk_runner=spy, policy_engine=policy)
            res_cancel = cancel_adapter.execute("work", project="Agent-PMO", cwd=str(wt), isolated_worktree=True, cancel_event=ev)
            self.assertFalse(res_cancel.ok)
            self.assertTrue(res_cancel.cancelled)
            self.assertEqual(invoked["n"], 0)

            # Leading-dash project, dot project, non-int max-iterations, null byte in context rejected cleanly
            inj_adapter = OpenHandsAdapter(sdk_runner=lambda *_: (0, '{"summary":"ok"}', ""), policy_engine=policy)
            self.assertTrue(inj_adapter.plan("hi", project="--allow-yolo", cwd=str(wt)).evidence.get("allowlist_rejected"))
            self.assertTrue(inj_adapter.plan("hi", project=".", cwd=str(wt)).evidence.get("allowlist_rejected"))
            self.assertTrue(inj_adapter.plan("hi", project="Agent-PMO", cwd=str(wt), extra_flags={"--max-iterations": "abc"}).evidence.get("allowlist_rejected"))
            self.assertTrue(inj_adapter.plan("hi", project="Agent-PMO", cwd=str(wt), context="bad\x00ctx").evidence.get("allowlist_rejected"))
            self.assertTrue(inj_adapter.plan("hi", project="Agent-PMO", cwd=str(wt), extra_flags={"--allow": "yolo"}).evidence.get("allowlist_rejected"))

            # Subprocess runner forwards model, base-url, and allowed-tools
            seen_argv: list[str] = []

            def sub_runner(argv, env, cwd, timeout, cancel_ev):
                seen_argv.extend(argv)
                return 0, '{"summary":"sub ok"}', ""

            sub_adapter = OpenHandsAdapter(subprocess_runner=sub_runner, policy_engine=policy)
            self.assertTrue(sub_adapter.plan("check", project="Agent-PMO", cwd=str(wt)).ok)
            self.assertIn("--model", seen_argv)
            self.assertIn("--base-url", seen_argv)
            self.assertIn("--allowed-tools", seen_argv)

            # Malformed output fails closed
            bad_adapter = OpenHandsAdapter(sdk_runner=lambda *_: (0, "not-json-output", ""), policy_engine=policy)
            self.assertEqual(bad_adapter.plan("scan", project="Agent-PMO", cwd=str(wt)).exit_code, 65)

            # Live disabled stub reports available=False, live_bridge_ready=False, and redacts URL userinfo
            disabled = OpenHandsAdapter(
                base_url="http://user:pass@127.0.0.1:11434",
                policy_engine=policy,
                live_enabled=True,
                allow_metered_api=True,
            )
            health = disabled.health()
            self.assertFalse(health["available"])
            self.assertFalse(health["live_bridge_ready"])
            self.assertNotIn("pass", health["base_url"])

            # Quota exhaustion triggers MultiAgentRouter failover
            self.assertEqual(route_message("@oh debug failure"), ["openhands"])
            self.assertEqual(route_message("@openhands-sdk check"), ["openhands"])
            oh_quota = OpenHandsAdapter(sdk_runner=lambda *_: (429, "", "HTTP 429 quota exceeded"), policy_engine=policy)
            self.assertTrue(oh_quota.execute("fix bug", project="Agent-PMO", cwd=str(wt), isolated_worktree=True).quota_exhausted)
            store = HermesStore(":memory:")
            try:
                router = MultiAgentRouter(
                    providers={
                        "openhands": FakeProvider("openhands", handler=lambda *_: oh_quota.execute("fix bug", project="Agent-PMO", cwd=str(wt), isolated_worktree=True)),
                        "claude": FakeProvider("claude"),
                    },
                    store=store,
                )
                turn = router.dispatch_turn(message="@openhands fix bug", project="Agent-PMO", cwd=str(wt))
                self.assertTrue(turn["ok"])
                self.assertEqual(turn["agents"], ["claude"])
                self.assertIn("openhands", store.exhausted_agents())
            finally:
                store.close()


if __name__ == "__main__":
    unittest.main()
