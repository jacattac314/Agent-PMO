"""Regression tests for hub.chat-says-verified in hermes.router."""

from __future__ import annotations

import unittest

from hermes.providers import FakeProvider, ProviderResult
from hermes.router import MultiAgentRouter, consolidate_response, verify_deliverables
from hermes.storage import HermesStore


class RouterVerificationIntegrityTests(unittest.TestCase):
    def test_unverified_chat_reply_is_never_labeled_verified(self) -> None:
        res = ProviderResult(agent="claude", ok=True, exit_code=0, output="All done! Tests passed.")
        verdict = verify_deliverables([res])
        self.assertFalse(verdict["verified"], "Prose reply with no executed check must never be marked verified")
        self.assertTrue(verdict["completed"])

        consolidated = consolidate_response([res], node_id="local", project="demo")
        self.assertEqual(consolidated["status"], "unverified")
        self.assertNotIn("Status: verified", consolidated["summary"])

    def test_reply_with_passing_check_evidence_is_labeled_verified(self) -> None:
        res = ProviderResult(
            agent="claude",
            ok=True,
            exit_code=0,
            output="Fixed bug.",
            evidence={"checks_passed": True, "tests_run": 4},
        )
        verdict = verify_deliverables([res])
        self.assertTrue(verdict["verified"])
        consolidated = consolidate_response([res], node_id="local", project="demo")
        self.assertEqual(consolidated["status"], "verified")

    def test_dispatch_turn_succeeds_without_falsely_claiming_verified(self) -> None:
        store = HermesStore(":memory:")
        try:
            router = MultiAgentRouter(providers={"gemini": FakeProvider("gemini")}, store=store)
            turn = router.dispatch_turn(message="@gemini summarize README", project="Agent-PMO")
            self.assertTrue(turn["ok"])
            self.assertEqual(turn["status"], "unverified")
        finally:
            store.close()


if __name__ == "__main__":
    unittest.main()
