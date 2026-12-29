import tempfile
import unittest
from pathlib import Path
from assurance.execution_controller import (
    Action, Receipt, Observation, ExecutionJournal, ExecutionController,
)

OLD = "a" * 40
NEW = "b" * 40

def evidence(**overrides):
    return dict(sha=NEW, ci_sha=NEW, ci_conclusion="success",
                functional_diff_verified=True, architecture_updated=True,
                pr_open=True, author="builder", reviewer="auditor",
                review_sha=NEW, review_result="approved", test_sha=NEW,
                diff_base_sha=OLD, diff_head_sha=NEW, descends_from_baseline=True,
                commit_author_verified=True,
                test_command="python -m unittest", tests_passed=6, tests_failed=0) | overrides


class ControllerTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.path = Path(self.tmp.name) / "knowledge.db"
        self.journal = ExecutionJournal(self.path)
        self.calls = []
        self.alerts = []
        self.a = Action("worker", "project", "device", ("attempt-one",))
        self.b = Action("fallback", "project", "device", ("attempt-two",))

    def dispatch(self, action):
        self.calls.append(action)
        return Receipt(action.key(), "receipt-" + action.tool, True)

    def controller(self, policy=lambda a: True, tools=None, observe=None):
        return ExecutionController(
            self.journal, policy,
            {"worker": self.dispatch, "fallback": self.dispatch} if tools is None else tools,
            observe or (lambda a, r: Observation(r.receipt_id, evidence())),
            lambda *args: self.alerts.append(args) or True)

    def test_mandatory_dispatch_and_readback(self):
        result = self.controller().run("run", (self.a,), OLD)
        self.assertEqual(result["status"], "verified")
        self.assertEqual(self.calls, [self.a])
        self.assertEqual(result["sha"], NEW)

    def test_no_authorization_no_dispatch(self):
        result = self.controller(policy=lambda a: False).run("run", (self.a, self.b), OLD)
        self.assertEqual(result["status"], "escalation_required")
        self.assertEqual(self.calls, [])
        self.assertEqual(len(self.alerts), 1)

    def test_unknown_tool_never_dispatch(self):
        self.assertEqual(self.controller(tools={}).run("run", (self.a,), OLD)["status"], "escalation_required")

    def test_narrative_cannot_pass(self):
        self.assertEqual(self.controller(tools={"worker": lambda a: "done"}).run(
            "run", (self.a,), OLD)["status"], "escalation_required")

    def test_gate_rejects_stale_ci_self_review_and_missing_diff(self):
        for i, overrides in enumerate(({"ci_sha": OLD}, {"reviewer": "builder"},
                                        {"functional_diff_verified": False}, {"sha": OLD},
                                        {"architecture_updated": False}, {"tests_passed": 0},
                                        {"tests_failed": 1}, {"test_sha": OLD}, {"diff_base_sha": NEW},
                                        {"descends_from_baseline": False}, {"commit_author_verified": False})):
            controller = self.controller(observe=lambda a, r: Observation(r.receipt_id, evidence(**overrides)))
            self.assertEqual(controller.run(str(i), (self.a,), OLD)["status"], "escalation_required")
            self.assertTrue(self.journal.reconcile(self.a.project, str(i), lambda p, r: True))

    def test_retry_distinct_and_reauthorized(self):
        checked = []
        def fail(a):
            self.calls.append(a)
            return Receipt(a.key(), "failed", False, True)
        def policy(a):
            checked.append(a)
            return True
        c = self.controller(policy=policy, tools={"worker": fail, "fallback": self.dispatch})
        self.assertEqual(c.run("run", (self.a, self.b), OLD)["status"], "verified")
        self.assertEqual(checked, [self.a, self.b])
        self.assertEqual(self.calls, [self.a, self.b])

    def test_no_third_attempt_and_no_identical_retry(self):
        c = self.controller()
        for actions in ((self.a,self.a), (self.a,self.b,self.a)):
            with self.assertRaises(ValueError):
                c.run("run", actions, OLD)
        self.assertEqual(self.calls, [])

    def test_unknown_effect_never_retry(self):
        def crash(a):
            self.calls.append(a)
            raise TimeoutError("private raw output")
        c = self.controller(tools={"worker": crash, "fallback": self.dispatch})
        result = c.run("run", (self.a, self.b), OLD)
        self.assertEqual(result["status"], "escalation_required")
        self.assertEqual(self.calls, [self.a])
        self.assertNotIn("private raw output", str(result))

    def test_receipt_binding(self):
        c = self.controller(observe=lambda a, r: Observation("different", evidence()))
        self.assertEqual(c.run("run", (self.a, self.b), OLD)["status"], "escalation_required")
        self.assertEqual(self.calls, [self.a])

    def test_pending_evidence_never_retries_by_default(self):
        c = self.controller(observe=lambda a, r: Observation(r.receipt_id, evidence(ci_conclusion=None)))
        self.assertEqual(c.run("run", (self.a, self.b), OLD)["status"], "escalation_required")
        self.assertEqual(self.calls, [self.a])

    def test_restart_does_not_duplicate(self):
        c = self.controller()
        initial = c.run("run", (self.a,), OLD)
        self.journal = ExecutionJournal(self.path)
        self.assertEqual(self.controller().run("run", (self.a,), OLD), initial)
        self.assertEqual(self.calls, [self.a])
        with self.assertRaises(ValueError):
            self.controller().run("run", (self.b,), OLD)

    def test_two_failures_escalate_once(self):
        c = self.controller(observe=lambda a, r: Observation(r.receipt_id, evidence(ci_conclusion="failure"), True))
        result = c.run("run", (self.a, self.b), OLD)
        self.assertEqual(result["status"], "escalation_required")
        self.assertEqual(len(result["attempts"]), 2)
        self.assertEqual(len(self.alerts), 1)
        c.run("run", (self.a, self.b), OLD)
        self.assertEqual(len(self.alerts), 1)

    def test_unfinished_claim_never_dispatches_duplicate(self):
        import hashlib, json
        key = hashlib.sha256(json.dumps([OLD, [self.a.key()]]).encode()).hexdigest()
        self.journal.claim("run", key, self.a.project)
        self.assertEqual(self.controller().run("run", (self.a,), OLD)["status"], "in_progress")
        self.assertEqual(self.calls, [])

    def test_unknown_effect_blocks_new_hour_until_reconciled(self):
        def crash(a):
            self.calls.append(a)
            raise TimeoutError()
        self.controller(tools={"worker": crash}).run("hour1", (self.a,), OLD)
        self.assertEqual(self.controller().run("hour2", (self.a,), OLD)["status"], "blocked")
        self.assertEqual(self.calls, [self.a])
        self.assertFalse(self.journal.reconcile("project", "hour1", lambda p, r: False))
        self.assertTrue(self.journal.reconcile("project", "hour1", lambda p, r: True))
        self.assertEqual(self.controller().run("hour2", (self.a,), OLD)["status"], "verified")

    def test_stale_claim_escalates_without_replay(self):
        import hashlib, json
        now = [100]
        self.journal = ExecutionJournal(self.path, clock=lambda: now[0], lease_seconds=5)
        key = hashlib.sha256(json.dumps([OLD, [self.a.key()]]).encode()).hexdigest()
        self.journal.claim("run", key, "project")
        now[0] = 106
        result = self.controller().run("run", (self.a,), OLD)
        self.assertEqual(result["status"], "escalation_required")
        self.assertTrue(result["notification_delivered"])
        self.assertEqual(self.controller().run("hour2", (self.a,), OLD)["status"], "blocked")
        self.assertEqual(self.calls, [])
        self.assertEqual(len(self.alerts), 1)

    def test_notification_failure_is_visible(self):
        c = self.controller(policy=lambda a: False)
        def broken(*args):
            raise RuntimeError()
        c.escalate = broken
        result = c.run("run", (self.a,), OLD)
        self.assertEqual(result["status"], "escalation_required")
        self.assertFalse(result["notification_delivered"])
        self.assertEqual(c.run("run", (self.a,), OLD), result)

    def test_new_hour_escalates_stale_claim(self):
        import hashlib, json
        now = [100]
        self.journal = ExecutionJournal(self.path, clock=lambda: now[0], lease_seconds=5)
        key = hashlib.sha256(json.dumps([OLD, [self.a.key()]]).encode()).hexdigest()
        self.journal.claim("old", key, "project")
        now[0] = 106
        result = self.controller().run("new", (self.a,), OLD)
        self.assertEqual(result["status"], "escalation_required")
        self.assertEqual(self.alerts[0][0], "old")
        self.assertEqual(self.calls, [])

    def test_policy_exception_fails_closed(self):
        def broken(action):
            raise RuntimeError("no policy")
        self.assertEqual(self.controller(policy=broken).run("run", (self.a,), OLD)["status"], "escalation_required")
        self.assertEqual(self.calls, [])
