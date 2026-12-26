"""Tests for subscription-first clean_env(), Antigravity P0 contract gates, and multi-agent routing/failover."""

from __future__ import annotations

import json
import threading
import unittest

from hermes.antigravity_adapter import AntigravityAdapter
from hermes.policy import PolicyEngine
from hermes.providers import STRIPPED_API_KEY_VARS, FakeProvider, ProviderResult, clean_env
from hermes.router import MultiAgentRouter, build_coordination_plan, route_message
from hermes.storage import HermesStore


class ProvidersAntigravityRouterTests(unittest.TestCase):
    def test_clean_env_strips_all_metered_api_keys(self) -> None:
        dirty = {var: f"sk-secret-{i}" for i, var in enumerate(STRIPPED_API_KEY_VARS)}
        dirty["PATH"] = "/usr/bin"
        cleaned = clean_env(dirty)
        for var in STRIPPED_API_KEY_VARS:
            self.assertNotIn(var, cleaned)
        self.assertEqual(cleaned["PATH"], "/usr/bin")

    def test_antigravity_p0_mocked_contract_gates(self) -> None:
        policy = PolicyEngine(authorized_devices={"mac-studio"})
        captured: dict[str, object] = {}

        # 1. Successful dispatch + allowlisted argv + redaction + live_verified=False
        def ok_runner(argv, env, cwd, timeout, cancel_ev):
            captured["argv"] = argv
            captured["env"] = env
            payload = {"summary": "Patched module using key sk-proj-1234567890abcdef at /Users/jack/Projects/a", "files_changed": ["a.py"]}
            return 0, json.dumps(payload), ""

        adapter = AntigravityAdapter(runner=ok_runner, policy_engine=policy, device_id="mac-studio")
        self.assertFalse(adapter.capabilities().live_verified)
        res = adapter.execute("fix bug", project="Agent-PMO", approval_granted=True, extra_flags={"--max-turns": "3"})
        self.assertTrue(res.ok)
        self.assertEqual(res.exit_code, 0)
        self.assertNotIn("sk-proj-1234567890abcdef", res.output)
        self.assertNotIn("/Users/jack/", res.output)
        self.assertFalse(res.evidence["live_verified"])
        self.assertIn("--headless", captured["argv"])
        self.assertIn("--max-turns", captured["argv"])

        # 2. Denied permission / missing approval blocks BEFORE runner invoked
        called = {"count": 0}

        def spy_runner(*_args):
            called["count"] += 1
            return 0, '{"summary":"should not run"}', ""

        gated = AntigravityAdapter(runner=spy_runner, policy_engine=policy, device_id="mac-studio")
        res_unapproved = gated.execute("write code", project="Agent-PMO", approval_granted=False)
        self.assertFalse(res_unapproved.ok)
        self.assertEqual(called["count"], 0)
        self.assertTrue(res_unapproved.evidence.get("policy_blocked"))

        # 3. Timeout
        timeout_adapter = AntigravityAdapter(runner=lambda *_: (124, "", "timed out"), policy_engine=policy)
        res_to = timeout_adapter.plan("analyze", project="Agent-PMO")
        self.assertFalse(res_to.ok)
        self.assertEqual(res_to.exit_code, 124)

        # 4. Malformed output fails closed
        bad_json_adapter = AntigravityAdapter(runner=lambda *_: (0, "not-json-prose", ""), policy_engine=policy)
        res_bad = bad_json_adapter.plan("analyze", project="Agent-PMO")
        self.assertFalse(res_bad.ok)
        self.assertTrue(res_bad.evidence.get("malformed_output"))

        # 5. Cancellation
        ev = threading.Event()
        ev.set()
        cancel_adapter = AntigravityAdapter(runner=lambda *_: (130, "", "cancelled"), policy_engine=policy)
        res_cancel = cancel_adapter.execute("work", project="Agent-PMO", approval_granted=True, cancel_event=ev)
        self.assertFalse(res_cancel.ok)
        self.assertTrue(res_cancel.cancelled)

        # 6. No shell injection / disallowed flag rejection
        res_inj_flag = adapter.plan("hi", project="Agent-PMO", extra_flags={"--evil-shell": "1"})
        self.assertFalse(res_inj_flag.ok)
        self.assertTrue(res_inj_flag.evidence.get("allowlist_rejected"))
        res_inj_proj = adapter.plan("hi", project="Agent-PMO; rm -rf /")
        self.assertFalse(res_inj_proj.ok)
        res_inj_val = adapter.plan("hi", project="Agent-PMO", extra_flags={"--max-turns": "3; whoami"})
        self.assertFalse(res_inj_val.ok)

        # 7. Default runner fails closed when live_enabled=False
        live_disabled = AntigravityAdapter(policy_engine=policy, live_enabled=False)
        res_off = live_disabled.plan("hi", project="Agent-PMO")
        self.assertFalse(res_off.ok)
        self.assertIn("disabled", res_off.error)

    def test_routing_aliases_stages_and_persistent_quota_failover(self) -> None:
        self.assertEqual(route_message("@gpt debug test"), ["codex"])
        self.assertEqual(route_message("@agy summarize diagram"), ["gemini"])
        self.assertEqual(route_message("Please research this PDF"), ["gemini"])
        self.assertEqual(route_message("Please implement unit test"), ["codex"])
        self.assertEqual(build_coordination_plan(["local", "codex", "gemini"]), [["gemini"], ["codex"], ["local"]])

        store = HermesStore(":memory:")
        try:
            antigravity_quota = AntigravityAdapter(
                runner=lambda *_: (429, "", "HTTP 429 quota exceeded"),
                policy_engine=PolicyEngine(authorized_devices={"mac-studio"}),
            )
            claude_quota = FakeProvider(
                "claude",
                handler=lambda _m, _p, _proj: ProviderResult(
                    agent="claude", ok=False, exit_code=1, output="", error="rate limit reached", quota_exhausted=True
                ),
            )
            gemini_ok = FakeProvider("gemini")
            codex_ok = FakeProvider("codex")
            router = MultiAgentRouter(
                providers={"claude": claude_quota, "gemini": gemini_ok, "codex": codex_ok, "antigravity": antigravity_quota},
                store=store,
            )

            # @claude exhausts -> automatically fails over to gemini and records exhaustion in SQLite
            turn = router.dispatch_turn(message="@claude review architecture", project="Agent-PMO")
            self.assertTrue(turn["ok"])
            self.assertEqual(turn["agents"], ["gemini"])
            self.assertIn("claude", store.exhausted_agents())
            self.assertEqual(turn["details"][0]["evidence"].get("failover_from"), "claude")

            # Staged coordinate handoff passes Stage 1 output into Stage 2 context
            handoff_turn = router.dispatch_turn(message="@gemini @codex coordinate plan", project="Agent-PMO", mode="coordinate")
            self.assertTrue(handoff_turn["ok"])
            self.assertEqual(handoff_turn["agents"], ["gemini", "codex"])
            self.assertIn("Prior teammate handoff", codex_ok.calls[-1]["context"])

            # Parallel execution runs both agents cleanly
            par_turn = router.dispatch_turn(message="@gemini @codex run parallel", project="Agent-PMO", mode="parallel")
            self.assertTrue(par_turn["ok"])
            self.assertEqual(set(par_turn["agents"]), {"gemini", "codex"})
        finally:
            store.close()


if __name__ == "__main__":
    unittest.main()
