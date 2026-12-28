"""Tests for deterministic shared policy gate, approval binding, EAC governance, and security controls."""

from __future__ import annotations

import datetime as dt
import tempfile
import unittest
from pathlib import Path

from hermes.eac import EACSession, EACVerdict, EvidenceRecord
from hermes.policy import Decision, Job, PolicyEngine, PolicyRequest, State, validate_project_path
from hermes.security import PREVIEW_CSP, SessionManager, check_csrf_origin, verify_bearer_token


class PolicyEACSecurityTests(unittest.TestCase):
    def test_reference_job_state_machine_and_expiry(self) -> None:
        now = dt.datetime(2026, 12, 21, 12, 0, tzinfo=dt.timezone.utc)
        j = Job(project="Agent-PMO", device="macbook", sensitive=True)
        j.route(online=False, allowed=True)
        self.assertEqual(j.state, State.QUEUED)

        j2 = Job(project="Agent-PMO", device="macbook", sensitive=True)
        j2.route(online=True, allowed=True)
        self.assertEqual(j2.state, State.APPROVAL)
        with self.assertRaises(ValueError):
            j2.approve(actor="claude", now=now)  # Model cannot approve!
        j2.approve(actor="jack", expires_at=now + dt.timedelta(minutes=5), now=now)
        self.assertEqual(j2.state, State.READY)

        # Expired at dispatch time blocks start
        with self.assertRaises(ValueError):
            j2.start(online=True, allowed=True, now=now + dt.timedelta(minutes=10))
        self.assertEqual(j2.state, State.EXPIRED)

        # Valid finish requires exit_code == 0, non-empty evidence, and checks_passed
        j3 = Job(project="Agent-PMO", device="mac-studio", sensitive=False)
        j3.route(online=True, allowed=True)
        j3.start(online=True, allowed=True)
        j3.finish(exit_code=0, evidence="", checks_passed=True)
        self.assertEqual(j3.state, State.FAILED)

    def test_policy_engine_fail_closed_and_sandbox_roots(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            root = Path(td) / "Projects"
            proj = root / "Agent-PMO"
            proj.mkdir(parents=True)
            outside = Path(td) / "Outside"
            outside.mkdir()

            ok, _, _ = validate_project_path(proj, [root])
            self.assertTrue(ok)
            ok_trav, _, _ = validate_project_path(f"{proj}/../Outside", [root])
            self.assertFalse(ok_trav)
            ok_out, _, _ = validate_project_path(outside, [root])
            self.assertFalse(ok_out)

            engine = PolicyEngine(
                allowed_roots=[root],
                authorized_devices={"mac-studio", "macbook", "surface"},
                device_projects={"surface": {"Agent-PMO"}},
            )
            self.assertEqual(
                engine.evaluate(PolicyRequest("run_tests", "Agent-PMO", "surface", str(proj))).decision,
                Decision.ALLOW,
            )
            self.assertEqual(
                engine.evaluate(PolicyRequest("worktree_merge", "Agent-PMO", "mac-studio", str(proj))).decision,
                Decision.REQUIRE_APPROVAL,
            )
            self.assertEqual(
                engine.evaluate(PolicyRequest("unknown_magic_op", "Agent-PMO", "mac-studio", str(proj))).decision,
                Decision.DENY,
            )
            self.assertEqual(
                engine.evaluate(PolicyRequest("run_tests", "OtherRepo", "surface", str(proj))).decision,
                Decision.DENY,
            )
            self.assertEqual(
                engine.evaluate(PolicyRequest("run_tests", "Agent-PMO", "rogue-box", str(proj))).decision,
                Decision.DENY,
            )

            # External policy error must fail closed (DENY).
            def exploding_opa(_req: PolicyRequest) -> Decision:
                raise RuntimeError("OPA unreachable")

            opa_engine = PolicyEngine(allowed_roots=[root], authorized_devices={"mac-studio"}, external_evaluator=exploding_opa)
            res = opa_engine.evaluate(PolicyRequest("run_tests", "Agent-PMO", "mac-studio", str(proj)))
            self.assertEqual(res.decision, Decision.DENY)
            self.assertEqual(res.rule_id, "policy_error_fail_closed")

    def test_approval_binding_revalidation(self) -> None:
        now = dt.datetime(2026, 12, 21, 12, 0, tzinfo=dt.timezone.utc)
        job = {"job_id": "j1", "action": "worktree_merge", "project": "Agent-PMO", "node_id": "mac-studio", "payload_hash": "abc"}
        good = {
            "approval_id": "a1",
            "job_id": "j1",
            "action": "worktree_merge",
            "project": "Agent-PMO",
            "device": "mac-studio",
            "payload_hash": "abc",
            "decision": "approved",
            "actor": "jack",
            "expires_at": "2026-12-21T12:15:00Z",
        }
        self.assertTrue(PolicyEngine.validate_approval(good, job=job, now=now)[0])
        self.assertFalse(PolicyEngine.validate_approval({**good, "actor": "codex"}, job=job, now=now)[0])
        self.assertFalse(PolicyEngine.validate_approval({**good, "actor": "gpt-5"}, job=job, now=now)[0])
        self.assertTrue(PolicyEngine.validate_approval({**good, "actor": "o1iver"}, job=job, now=now)[0])
        self.assertFalse(PolicyEngine.validate_approval({**good, "device": "surface"}, job=job, now=now)[0])
        self.assertFalse(PolicyEngine.validate_approval({**good, "payload_hash": "tampered"}, job=job, now=now)[0])
        self.assertFalse(PolicyEngine.validate_approval(good, job=job, now=now + dt.timedelta(minutes=20))[0])

        # Verify Job.approve, HermesStore.decide_approval, parse_contract, and is_agent_actor share the same rules
        from hermes.contract import parse_contract
        from hermes.policy import is_agent_actor
        from hermes.storage import HermesStore

        self.assertFalse(is_agent_actor("o1iver"))
        self.assertTrue(is_agent_actor("o1"))
        self.assertTrue(is_agent_actor("o1-mini"))
        self.assertTrue(is_agent_actor("gpt-5"))
        j_model = Job(project="Agent-PMO", device="mac-studio", sensitive=True)
        j_model.route(online=True, allowed=True)
        with self.assertRaises(ValueError):
            j_model.approve(actor="gpt-5", now=now)
        j_model.approve(actor="o1iver", expires_at=now + dt.timedelta(minutes=5), now=now)
        self.assertEqual(j_model.state, State.READY)

        st = HermesStore(":memory:")
        try:
            st.upsert_node({"node_id": "mac-studio", "hostname": "mac", "os": "darwin"})
            created_job, _ = st.create_or_get_job(
                job_id="j-apr",
                project="Agent-PMO",
                node_id="mac-studio",
                action="worktree_merge",
                payload={"x": 1},
                sensitive=True,
                idempotency_key="ik-apr",
                state=State.APPROVAL.value,
            )
            apr = st.create_approval(
                job_id=created_job["job_id"],
                action="worktree_merge",
                project="Agent-PMO",
                device="mac-studio",
                payload_hash=created_job["payload_hash"],
                ttl_seconds=900,
                now=now,
            )
            res_apr = st.decide_approval(apr["approval_id"], decision="approved", actor="claude-3-7-sonnet", now=now)
            self.assertEqual(res_apr["decision"], "pending")
        finally:
            st.close()

        contract = parse_contract(
            "Objective: x\n"
            "Acceptance criteria:\n- AC1 [check:tests] pass\n"
            "Expected evidence: log\n"
            "Depends on: none\n"
            "Allowed paths: hermes/policy.py\n"
            "Minimum tests: 1\n"
            "Value: 10\n"
            "Risk: reversible\n"
            "Approved by: gpt-5\n",
            {"tests": {"protects": []}},
        )
        self.assertIn("an agent cannot approve a deliverable", contract.problems)

    def test_eac_blind_proposals_challenge_and_verdict(self) -> None:
        eac = EACSession(task_id="t1", project="Agent-PMO", sensitive=True)
        p1 = eac.submit_blind_proposal(
            author_agent="codex",
            summary="Add node_id dispatch",
            plan="Modify dispatcher",
            evidence=[EvidenceRecord(command="pytest", exit_code=0, output="12 passed", checks_passed=True)],
        )
        p2 = eac.submit_blind_proposal(author_agent="claude", summary="Alternative plan", plan="Alt")
        # Blind phase: codex only sees its own proposal
        self.assertEqual([p.proposal_id for p in eac.visible_proposals(requesting_agent="codex")], [p1.proposal_id])
        with self.assertRaises(RuntimeError):
            eac.submit_challenge(challenger_agent="claude", proposal_id=p1.proposal_id, verdict="support")

        eac.reveal()
        self.assertEqual(len(eac.visible_proposals(requesting_agent="codex")), 2)
        # Self-challenge rejected (exact name and same-family versioned model ID)
        with self.assertRaises(ValueError):
            eac.submit_challenge(challenger_agent="codex", proposal_id=p1.proposal_id, verdict="support")
        with self.assertRaises(ValueError):
            eac.submit_challenge(challenger_agent="gpt-5", proposal_id=p1.proposal_id, verdict="support")

        # Proposal without evidence rejected even if supported
        eac.submit_challenge(challenger_agent="codex", proposal_id=p2.proposal_id, verdict="support")
        self.assertEqual(eac.decide(p2.proposal_id)["verdict"], EACVerdict.REJECTED.value)

        # Proposal with passing evidence + independent support -> ready for human operator approval
        eac.submit_challenge(challenger_agent="claude", proposal_id=p1.proposal_id, verdict="support", findings=["clean diff"])
        decision = eac.decide(p1.proposal_id)
        self.assertEqual(decision["verdict"], EACVerdict.READY_FOR_APPROVAL.value)
        self.assertTrue(decision["operator_approval_required"])

    def test_security_bearer_session_csrf_and_csp(self) -> None:
        self.assertEqual(verify_bearer_token("Bearer x", "")[1], 503)
        self.assertEqual(verify_bearer_token(None, "tok")[1], 401)
        self.assertEqual(verify_bearer_token("Bearer wrong", "tok")[1], 401)
        self.assertEqual(verify_bearer_token("Bearer tok", "tok")[0], True)

        sm = SessionManager(access_token="secret-op", ttl_seconds=60)
        self.assertIsNone(sm.unlock("wrong"))
        cookie = sm.unlock("secret-op", actor="jack")
        self.assertIsNotNone(cookie)
        self.assertEqual(sm.verify_cookie(cookie)["actor"], "jack")
        self.assertIsNone(sm.verify_cookie(cookie + "tamper"))

        self.assertTrue(check_csrf_origin(method="GET", origin_header=None, allowed_origins=["http://127.0.0.1:8765"])[0])
        self.assertFalse(check_csrf_origin(method="POST", origin_header="https://evil.example", allowed_origins=["http://127.0.0.1:8765"])[0])
        self.assertTrue(check_csrf_origin(method="POST", origin_header="http://127.0.0.1:8765", allowed_origins=["http://127.0.0.1:8765"])[0])
        self.assertIn("sandbox", PREVIEW_CSP)


if __name__ == "__main__":
    unittest.main()
