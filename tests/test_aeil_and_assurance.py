"""Tests for unified AEIL quality gate (Implement->Test->Audit->Correct->Retest->Verify->Checkpoint) and assurance package."""

from __future__ import annotations

import tempfile
import unittest
from pathlib import Path

from assurance.collector import collect, evaluate
from assurance.gate import escalation, validate
from assurance.history import record
from hermes.aeil import AEILGate, AEILStageResult, verify_manifest
from hermes.storage import HermesStore


class AEILAndAssuranceTests(unittest.TestCase):
    def test_aeil_feedback_loop_manifest_tamper_and_idempotency(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            base = Path(td)
            store = HermesStore(base / "aeil.sqlite")
            ev_root = base / "evidence"
            notified: list[tuple[str, dict]] = []
            try:
                # Same implementer & auditor must be rejected
                with self.assertRaises(ValueError):
                    AEILGate(
                        store=store,
                        evidence_root=ev_root,
                        implement_fn=lambda i, fb: AEILStageResult(True, "impl"),
                        test_fn=lambda i, r: AEILStageResult(True, "test"),
                        audit_fn=lambda i, r, t: AEILStageResult(True, "audit"),
                        implementer_agent="codex",
                        auditor_agent="codex",
                    )

                # Iteration 1 fails test; Iteration 2 fails independent audit; Iteration 3 corrects & passes!
                def impl_fn(iteration: int, feedback: str) -> AEILStageResult:
                    return AEILStageResult(
                        ok=True,
                        summary=f"implemented iter {iteration} (fb={feedback[:40]})",
                        commit_sha="a" * 40,
                        artifacts={"patch.txt": f"diff iter {iteration}\n"},
                    )

                def test_fn(iteration: int, _impl: AEILStageResult) -> AEILStageResult:
                    if iteration == 1:
                        return AEILStageResult(ok=False, summary="unit test failed", exit_code=1, output="AssertionError")
                    return AEILStageResult(ok=True, summary="all tests passed", exit_code=0, output="12 passed", artifacts={"tests.txt": "12 passed\n"})

                def audit_fn(iteration: int, _impl: AEILStageResult, _test: AEILStageResult) -> AEILStageResult:
                    if iteration == 2:
                        return AEILStageResult(ok=False, summary="missing redaction check", output="audit rejected")
                    return AEILStageResult(ok=True, summary="independent audit approved", output="LGTM", artifacts={"audit.txt": "clean\n"})

                gate = AEILGate(
                    store=store,
                    evidence_root=ev_root,
                    implement_fn=impl_fn,
                    test_fn=test_fn,
                    audit_fn=audit_fn,
                    implementer_agent="codex",
                    auditor_agent="claude",
                    max_attempts=3,
                    notify_fn=lambda k, p: (notified.append((k, p)) or True),
                )

                res = gate.run(job_key="proj-v1", project="Agent-PMO", sensitive=True)
                self.assertEqual(res["status"], "verified")
                self.assertEqual(res["iteration"], 3)
                self.assertEqual(res["eac"]["verdict"], "ready_for_operator_approval")
                self.assertEqual(verify_manifest(ev_root / res["attempt_id"]), 4)
                self.assertEqual(len(notified), 1)

                # Idempotent re-run returns already_verified without re-running or duplicating notification
                res2 = gate.run(job_key="proj-v1", project="Agent-PMO")
                self.assertEqual(res2["status"], "already_verified")
                self.assertEqual(len(notified), 1)

                # Tampering with an evidence file triggers integrity_failed
                (ev_root / res["attempt_id"] / "tests.txt").write_text("TAMPERED\n", encoding="utf-8")
                res3 = gate.run(job_key="proj-v1", project="Agent-PMO")
                self.assertEqual(res3["status"], "integrity_failed")
            finally:
                store.close()

    def test_aeil_retry_budget_persists_and_resets_with_retry_blocked(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            base = Path(td)
            store = HermesStore(base / "aeil.sqlite")
            try:
                calls = {"n": 0}

                def fail_impl(i: int, _fb: str) -> AEILStageResult:
                    calls["n"] += 1
                    return AEILStageResult(ok=False, summary=f"boom {i}")

                gate = AEILGate(
                    store=store,
                    evidence_root=base / "ev",
                    implement_fn=fail_impl,
                    test_fn=lambda i, r: AEILStageResult(True, "ok"),
                    audit_fn=lambda i, r, t: AEILStageResult(True, "ok"),
                    max_attempts=2,
                )
                r1 = gate.run(job_key="fail-job", project="Agent-PMO")
                self.assertEqual(r1["status"], "blocked")
                self.assertEqual(calls["n"], 2)

                # Second invocation without retry_blocked consumes zero additional attempts
                r2 = gate.run(job_key="fail-job", project="Agent-PMO")
                self.assertEqual(r2["status"], "blocked")
                self.assertEqual(calls["n"], 2)

                # Explicit retry_blocked opens a fresh bounded budget
                r3 = gate.run(job_key="fail-job", project="Agent-PMO", retry_blocked=True)
                self.assertEqual(r3["status"], "blocked")
                self.assertEqual(calls["n"], 4)
            finally:
                store.close()

    def test_assurance_collector_gate_and_history(self) -> None:
        sha = "a" * 40
        pr = dict(head=dict(sha=sha), user=dict(login="worker"), state="open")
        runs = [dict(id=1, head_sha=sha, workflow_id=7, event="push", status="completed", conclusion="success")]
        files = [
            dict(filename="hermes/policy.py", status="modified", changes=10),
            dict(filename="docs/architecture/HERMES-SYSTEM.md", status="modified", changes=5),
        ]
        reviews = [dict(id=1, commit_id=sha, user=dict(login="auditor"), state="APPROVED")]

        ev = collect(pr, runs, files, reviews, 7)
        self.assertEqual(validate(ev), [])
        self.assertTrue(validate(ev, previous_sha=sha))  # unchanged commit rejected
        self.assertTrue(validate(collect(pr, runs, files, reviews, 8)))  # wrong workflow rejected

        # CHANGES_REQUESTED overrides prior approval
        reviews.append(dict(id=2, commit_id=sha, user=dict(login="auditor"), state="CHANGES_REQUESTED"))
        self.assertTrue(validate(collect(pr, runs, files, reviews, 7)))

        # Self-review rejected
        self.assertTrue(validate({**ev, "reviewer": "worker"}))
        self.assertFalse(escalation(1))
        self.assertTrue(escalation(2))

        with tempfile.TemporaryDirectory() as td:
            db = Path(td) / "history.db"
            self.assertEqual(record(db, "2026-12-21T20:00Z", False), (1, False))
            self.assertEqual(record(db, "2026-12-21T20:00Z", True), (1, False))  # idempotent first write wins
            self.assertEqual(record(db, "2026-12-21T21:00Z", False), (2, True))
            self.assertEqual(record(db, "2026-12-21T22:00Z", True), (0, False))
            # Missing hour counts toward escalation
            self.assertEqual(record(db, "2026-12-22T00:00Z", False), (2, True))

            eval_out = evaluate(db, "2026-12-22T01:00Z", ev)
            self.assertEqual(eval_out["failures"], [])
            self.assertFalse(eval_out["corrective_dispatch_required"])


if __name__ == "__main__":
    unittest.main()
