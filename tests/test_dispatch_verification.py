"""A directly dispatched job is verified only by check results, never by an agent's reply."""

import tempfile
import unittest
from pathlib import Path

from hermes.dispatcher import NodeDispatcher
from hermes.policy import PolicyEngine, State
from hermes.providers import FakeProvider
from hermes.router import MultiAgentRouter
from hermes.storage import HermesStore


class DispatchVerificationTests(unittest.TestCase):
    def setUp(self) -> None:
        tmp = tempfile.TemporaryDirectory(ignore_cleanup_errors=True)
        self.addCleanup(tmp.cleanup)
        base = Path(tmp.name)
        (base / "Demo").mkdir()
        self.store = HermesStore(base / "h.sqlite")
        self.addCleanup(self.store.close)
        self.reply: dict = {}
        self.calls = 0

        def http(*_args):
            self.calls += 1
            return 200, self.reply

        self.d = NodeDispatcher(
            hub_node_id="hub", store=self.store, policy=PolicyEngine(allowed_roots=[base]), node_auth_token="tok",
            local_router=MultiAgentRouter(store=self.store, providers={"codex": FakeProvider("codex")}), http_call=http,
        )
        for node, role in (("hub", "hub"), ("mac", "worker")):
            self.store.upsert_node({"node_id": node, "role": role, "platform": "macos", "url": "http://x", "online": True})

    def run_job(self, node: str) -> str:
        job = self.d.submit_scoped_job(project="Demo", node_id=node, action="run_tests", payload={"n": self.calls, "node": node})["job"]
        self.d.dispatch_job(job["job_id"])
        state = self.state(job)
        if state != State.FAILED.value:  # finished work never runs twice
            before = self.calls
            self.assertTrue(self.d.dispatch_job(job["job_id"])["idempotent_replay"])
            self.assertEqual((self.calls, self.state(job)), (before, state))
        return state

    def state(self, job: dict) -> str:
        return self.store.get_job(job["job_id"])["state"]

    def test_a_local_reply_is_unverified(self) -> None:
        self.assertEqual(self.run_job("hub"), State.UNVERIFIED.value)

    def test_a_remote_claim_is_unverified_without_check_results(self) -> None:
        for evidence in ({}, {"turn": {"ok": True}}, {"checks": {"passed": True, "checks": []}}, {"checks": {"passed": False, "checks": [{}]}}):
            self.reply = {"ok": True, "state": "verified", "evidence": evidence}
            self.assertEqual(self.run_job("mac"), State.UNVERIFIED.value, evidence)

    def test_remote_check_results_verify(self) -> None:
        self.reply = {"ok": True, "evidence": {"checks": {"passed": True, "checks": [{"exit_code": 0}]}}}
        self.assertEqual(self.run_job("mac"), State.VERIFIED.value)

    def test_a_remote_failure_is_failed(self) -> None:
        self.reply = {"ok": False, "evidence": {"checks": {"passed": True, "checks": [{}]}}}
        self.assertEqual(self.run_job("mac"), State.FAILED.value)


if __name__ == "__main__":
    unittest.main()
