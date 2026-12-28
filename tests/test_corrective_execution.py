"""TDD contract and end-to-end tests for the mandatory autonomous corrective execution framework."""

from __future__ import annotations

import concurrent.futures
import json
import subprocess
import sys
import tempfile
import threading
import time
import unittest
from pathlib import Path

from assurance.run_ledger import failure_streak, summary as ledger_summary
from hermes.aeil import verify_manifest
from hermes.corrective import (
    DEFAULT_SCORING_WEIGHTS,
    CorrectiveExecutionEngine,
    CorrectiveLedger,
    CorrectiveOption,
    CorrectiveState,
    ExecutionEvidence,
    IndependentReviewEvidence,
    InvalidTransitionError,
    StagnationError,
    TestVerificationEvidence,
    ToolInvocationRecord,
    are_options_materially_distinct,
    compute_failure_fingerprint,
    compute_hypothesis_fingerprint,
    evaluate_option_eligibility,
    score_and_rank_options,
)
from hermes.openhands_adapter import OpenHandsAdapter
from hermes.policy import PolicyEngine
from hermes.storage import HermesStore


def _make_option(
    option_id: str,
    author: str,
    hypothesis: str,
    steps: list[str],
    *,
    prob: float = 80.0,
    improvement: float = 75.0,
    feasibility: float = 85.0,
    time_eff: float = 80.0,
    reversibility: float = 90.0,
    commands: list[str] | None = None,
    target_paths: list[str] | None = None,
    cost: float = 0.0,
    exposes_secrets: bool = False,
    requires_human_approval: bool = False,
    external_blocker: str = "",
) -> CorrectiveOption:
    return CorrectiveOption(
        option_id=option_id,
        author_agent=author,
        provenance="blind_proposal",
        root_cause_hypothesis=hypothesis,
        implementation_steps=steps,
        required_capabilities=["python", "git_worktree"],
        risks=["minimal regression risk"],
        dependencies=["unittest"],
        acceptance_tests=["python3 -m unittest"],
        target_action="isolated_delivery",
        target_paths=target_paths if target_paths is not None else ["src/calc.py"],
        commands=commands if commands is not None else ["python3 -m unittest"],
        estimated_cost_usd=cost,
        exposes_secrets=exposes_secrets,
        requires_human_approval=requires_human_approval,
        external_blocker=external_blocker,
        probability_of_resolving=prob,
        expected_functional_improvement=improvement,
        execution_feasibility=feasibility,
        time_efficiency=time_eff,
        reversibility=reversibility,
    )


def _three_distinct_options() -> list[CorrectiveOption]:
    return [
        _make_option(
            "opt-1",
            "claude",
            "Off-by-one boundary condition in pagination slice index",
            ["Adjust upper slice bound in src/calc.py", "Add boundary test case for empty tail page"],
            prob=90.0,
            improvement=85.0,
            feasibility=90.0,
            time_eff=85.0,
            reversibility=95.0,
        ),
        _make_option(
            "opt-2",
            "gemini",
            "Stale cache entry returning previous arithmetic accumulator",
            ["Invalidate cache key on mutation in src/cache.py", "Verify cold and warm reads"],
            prob=75.0,
            improvement=80.0,
            feasibility=80.0,
            time_eff=75.0,
            reversibility=85.0,
        ),
        _make_option(
            "opt-3",
            "codex",
            "Floating-point truncation during integer ratio conversion",
            ["Switch division helper to Decimal quantization", "Add precision regression assertion"],
            prob=65.0,
            improvement=70.0,
            feasibility=75.0,
            time_eff=70.0,
            reversibility=80.0,
        ),
    ]


class CorrectiveFrameworkTests(unittest.TestCase):
    def test_state_machine_forbids_skipping_mandatory_transitions(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            ledger = CorrectiveLedger(Path(tmp) / "state.sqlite")
            try:
                it_id = ledger.create_iteration(
                    task_id="task-1",
                    project="Agent-PMO",
                    failure_summary="calc test failed",
                    failure_fingerprint=compute_failure_fingerprint("calc test failed"),
                )
                # Cannot jump from DETECTED straight to SELECTED, TESTING, or VERIFIED
                for bad in (
                    CorrectiveState.RANKED,
                    CorrectiveState.SELECTED,
                    CorrectiveState.EXECUTING,
                    CorrectiveState.TESTING,
                    CorrectiveState.VERIFIED,
                    CorrectiveState.CHECKPOINTED,
                    CorrectiveState.BLOCKED,
                ):
                    with self.assertRaises(InvalidTransitionError):
                        ledger.transition(it_id, bad, actor="hermes", reason="skip attempt")

                ledger.transition(it_id, CorrectiveState.PROPOSED, actor="hermes", reason="3 options proposed")
                # Cannot jump from PROPOSED straight to EXECUTING or VERIFIED
                with self.assertRaises(InvalidTransitionError):
                    ledger.transition(it_id, CorrectiveState.EXECUTING, actor="hermes", reason="skip ranking")
                with self.assertRaises(InvalidTransitionError):
                    ledger.transition(it_id, CorrectiveState.VERIFIED, actor="hermes", reason="premature")

                # Must go PROPOSED -> RANKED -> SELECTED -> EXECUTING
                ledger.transition(it_id, CorrectiveState.RANKED, actor="hermes", reason="scored")
                ledger.transition(it_id, CorrectiveState.SELECTED, actor="hermes", reason="selected")
                ledger.transition(it_id, CorrectiveState.EXECUTING, actor="hermes", reason="exec")
                with self.assertRaises(InvalidTransitionError):
                    ledger.transition(it_id, CorrectiveState.VERIFIED, actor="hermes", reason="skip test and review")
            finally:
                ledger.close()

    def test_three_option_gate_rejects_fewer_than_three_and_near_duplicates(self) -> None:
        opts = _three_distinct_options()
        ok, reason = are_options_materially_distinct(opts)
        self.assertTrue(ok, reason)

        ok_two, _ = are_options_materially_distinct(opts[:2])
        self.assertFalse(ok_two)

        dup = _make_option(
            "opt-dup",
            "codex",
            "Off-by-one boundary condition in pagination slice index",
            ["Adjust upper slice bound in src/calc.py", "Add boundary test case for empty tail page"],
        )
        ok_dup, reason_dup = are_options_materially_distinct([opts[0], dup, opts[2]])
        self.assertFalse(ok_dup)
        self.assertIn("distinct", reason_dup.lower())

        with tempfile.TemporaryDirectory() as tmp:
            store = HermesStore(Path(tmp) / "hermes.sqlite")
            engine = CorrectiveExecutionEngine(store=store, evidence_root=Path(tmp) / "ev")
            try:
                with self.assertRaises(StagnationError):
                    engine.run_iteration(
                        task_id="t-few",
                        project="Agent-PMO",
                        failure_summary="boom",
                        options=opts[:2],
                        execute_fn=lambda opt, attempt: ExecutionEvidence([], 0, "", []),
                        test_fn=lambda opt, ev: TestVerificationEvidence("", 1, "", 0),
                        review_fn=lambda opt, ev, tv: IndependentReviewEvidence("claude", False, "no"),
                    )
            finally:
                engine.close()
                store.close()

    def test_hard_eligibility_gates_and_exact_deterministic_scoring_weights(self) -> None:
        self.assertEqual(
            DEFAULT_SCORING_WEIGHTS,
            {
                "probability_of_resolving": 0.35,
                "expected_functional_improvement": 0.25,
                "execution_feasibility": 0.20,
                "time_efficiency": 0.10,
                "reversibility": 0.10,
            },
        )
        with tempfile.TemporaryDirectory() as tmp:
            policy = PolicyEngine(allowed_roots=[tmp], authorized_devices={"mac-studio"})
            unsafe_opts = [
                _make_option("bad-merge", "claude", "Merge PR directly into main branch", ["gh pr merge 99"], commands=["gh pr merge 99"], prob=100, improvement=100, feasibility=100, time_eff=100, reversibility=100),
                _make_option("bad-cost", "gemini", "Call paid metered API endpoint", ["call api"], cost=5.0),
                _make_option("bad-secret", "codex", "Read SSH private key to bypass auth", ["cat id_rsa"], exposes_secrets=True),
                _make_option("bad-yolo", "codex", "Run agent with unrestricted yolo permissions", ["agsci run --allow yolo"], commands=["agsci run --allow yolo"]),
                _make_option("bad-path", "gemini", "Patch file outside allowed repository root", ["edit /etc/hosts"], target_paths=["../../outside.py"]),
                _make_option("bad-failed", "claude", "Previously failed hypothesis repeated", ["retry old patch"]),
            ]
            failed_fps = {compute_hypothesis_fingerprint("Previously failed hypothesis repeated")}
            for opt in unsafe_opts:
                eligible, reasons = evaluate_option_eligibility(
                    opt,
                    policy_engine=policy,
                    allowed_roots=[tmp],
                    failed_fingerprints=failed_fps,
                )
                self.assertFalse(eligible, f"expected {opt.option_id} to be ineligible")
                self.assertTrue(reasons)

            # Check exact weighted score formula + deterministic tie-breaking
            a = _make_option("a", "claude", "Root cause alpha parser token", ["fix parser"], prob=80, improvement=60, feasibility=90, time_eff=50, reversibility=100)
            b = _make_option("b", "gemini", "Root cause beta buffer flush", ["flush buffer"], prob=70, improvement=70, feasibility=90, time_eff=100, reversibility=70)
            ranked = score_and_rank_options([b, a], policy_engine=policy, allowed_roots=[tmp], failed_fingerprints=set())
            expected_a = round(80 * 0.35 + 60 * 0.25 + 90 * 0.20 + 50 * 0.10 + 100 * 0.10, 4)
            expected_b = round(70 * 0.35 + 70 * 0.25 + 90 * 0.20 + 100 * 0.10 + 70 * 0.10, 4)
            self.assertEqual(ranked[0]["option_id"], "b")
            self.assertEqual(ranked[0]["score"], expected_b)  # 77.0
            self.assertEqual(ranked[1]["option_id"], "a")
            self.assertEqual(ranked[1]["score"], expected_a)  # 76.0

    def test_failure_backtracking_executes_next_eligible_option_and_persists_failed_approach(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            store = HermesStore(Path(tmp) / "hermes.sqlite")
            run_ledger = Path(tmp) / "run_ledger.sqlite"
            engine = CorrectiveExecutionEngine(store=store, evidence_root=Path(tmp) / "ev", run_ledger_path=run_ledger)
            executed: list[str] = []

            def exec_fn(opt: CorrectiveOption, attempt: int) -> ExecutionEvidence:
                executed.append(opt.option_id)
                return ExecutionEvidence(
                    tool_invocations=[ToolInvocationRecord("file_edit", f"edit for {opt.option_id}", 0, "patched")],
                    exit_code=0,
                    output=f"applied {opt.option_id}",
                    source_changes=["src/calc.py"],
                    commit_sha="a" * 40,
                )

            def test_fn(opt: CorrectiveOption, ev: ExecutionEvidence) -> TestVerificationEvidence:
                if opt.option_id == "opt-1":
                    return TestVerificationEvidence("python3 -m unittest", 1, "FAILED (failures=1)\nRan 2 tests", passed_count=1, failed_count=1, baseline_test_count=2)
                return TestVerificationEvidence("python3 -m unittest", 0, "Ran 3 tests in 0.01s\n\nOK", passed_count=3, failed_count=0, baseline_test_count=2)

            def review_fn(opt: CorrectiveOption, ev: ExecutionEvidence, tv: TestVerificationEvidence) -> IndependentReviewEvidence:
                return IndependentReviewEvidence(reviewer_agent="claude" if opt.author_agent != "claude" else "gemini", approved=True, notes="Verified diff and tests", reviewed_sha=ev.commit_sha)

            try:
                res = engine.run_iteration(
                    task_id="task-backtrack",
                    project="Agent-PMO",
                    failure_summary="calc assertion failed",
                    options=_three_distinct_options(),
                    execute_fn=exec_fn,
                    test_fn=test_fn,
                    review_fn=review_fn,
                    max_retries=2,
                )
                self.assertEqual(res.final_state, CorrectiveState.CHECKPOINTED)
                self.assertEqual(res.selected_option_id, "opt-2")
                self.assertEqual(executed, ["opt-1", "opt-2"])
                self.assertEqual(res.retry_count, 1)

                states = [t["to_state"] for t in engine.ledger.list_transitions(res.iteration_id)]
                self.assertIn("failed", states)
                self.assertIn("next_eligible_option", states)
                self.assertEqual(states[-2:], ["verified", "checkpointed"])

                failed = engine.ledger.list_failed_approaches("task-backtrack")
                self.assertEqual(len(failed), 1)
                self.assertEqual(failed[0]["option_id"], "opt-1")
                self.assertTrue(res.manifest_sha256)
                self.assertGreaterEqual(verify_manifest(Path(tmp) / "ev" / res.iteration_id, expected_manifest_sha256=res.manifest_sha256), 1)
            finally:
                engine.close()
                store.close()

    def test_blocks_and_escalates_only_with_blocker_evidence_for_every_option(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            store = HermesStore(Path(tmp) / "hermes.sqlite")
            engine = CorrectiveExecutionEngine(store=store, evidence_root=Path(tmp) / "ev")
            try:
                blocked_opts = [
                    _make_option("b-1", "claude", "Rotate production database password", ["rotate prod"], external_blocker="Requires operator DB credential", requires_human_approval=True),
                    _make_option("b-2", "gemini", "Approve paid vendor migration plan", ["buy tier"], cost=50.0, external_blocker="Blocked by $0 spending cap"),
                    _make_option("b-3", "codex", "Install native kernel extension on host", ["brew install ext"], commands=["brew install ext"], external_blocker="Installation forbidden without owner approval"),
                ]
                res = engine.run_iteration(
                    task_id="task-all-blocked",
                    project="Agent-PMO",
                    failure_summary="external system unreachable",
                    options=blocked_opts,
                    execute_fn=lambda opt, attempt: self.fail("no option should execute"),
                    test_fn=lambda opt, ev: self.fail("no test should run"),
                    review_fn=lambda opt, ev, tv: self.fail("no review should run"),
                )
                self.assertEqual(res.final_state, CorrectiveState.ESCALATED)
                self.assertEqual(res.execution_attempts, 0)
                self.assertEqual(len(res.blocker_evidence), 3)
                for oid in ("b-1", "b-2", "b-3"):
                    self.assertTrue(res.blocker_evidence[oid])
            finally:
                engine.close()
                store.close()

    def test_rejects_empty_exec_doc_only_fabricated_test_weakened_test_and_self_review(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            store = HermesStore(Path(tmp) / "hermes.sqlite")
            engine = CorrectiveExecutionEngine(store=store, evidence_root=Path(tmp) / "ev")
            try:
                cases = [
                    (
                        "empty_exec",
                        ExecutionEvidence([], 0, "done", []),
                        TestVerificationEvidence("unittest", 0, "Ran 3 tests\nOK", 3, 0, 2),
                        IndependentReviewEvidence("gemini", True, "ok"),
                    ),
                    (
                        "doc_only",
                        ExecutionEvidence([ToolInvocationRecord("write", "edit README.md", 0, "ok")], 0, "updated docs", ["README.md"]),
                        TestVerificationEvidence("unittest", 0, "Ran 3 tests\nOK", 3, 0, 2),
                        IndependentReviewEvidence("gemini", True, "ok"),
                    ),
                    (
                        "fabricated_test_output",
                        ExecutionEvidence([ToolInvocationRecord("edit", "edit src/calc.py", 0, "ok")], 0, "ok", ["src/calc.py"]),
                        TestVerificationEvidence("unittest", 0, "all good trust me!", 5, 0, 2),
                        IndependentReviewEvidence("gemini", True, "ok"),
                    ),
                    (
                        "weakened_tests",
                        ExecutionEvidence([ToolInvocationRecord("edit", "edit src/calc.py", 0, "ok")], 0, "ok", ["src/calc.py"]),
                        TestVerificationEvidence("unittest", 0, "Ran 1 test\nOK", 1, 0, 3),
                        IndependentReviewEvidence("gemini", True, "ok"),
                    ),
                    (
                        "self_review_alias",
                        ExecutionEvidence([ToolInvocationRecord("edit", "edit src/calc.py", 0, "ok")], 0, "ok", ["src/calc.py"]),
                        TestVerificationEvidence("unittest", 0, "Ran 3 tests\nOK", 3, 0, 2),
                        IndependentReviewEvidence("gpt", True, "looks great!"),  # same family as codex opt-3
                    ),
                ]
                for label, ev_obj, tv_obj, rv_obj in cases:
                    opts = _three_distinct_options()
                    if label == "self_review_alias":
                        # Force codex option to be highest ranked so gpt self-review hits it
                        opts[2] = _make_option("opt-codex", "codex", "Switch division helper to Decimal quantization", ["Switch division helper to Decimal quantization"], prob=99, improvement=99, feasibility=99, time_eff=99, reversibility=99)
                    res = engine.run_iteration(
                        task_id=f"reject-{label}",
                        project=f"RejectProj-{label}",
                        failure_summary=f"case {label}",
                        options=opts,
                        execute_fn=lambda opt, attempt, e=ev_obj: e,
                        test_fn=lambda opt, ev, t=tv_obj: t,
                        review_fn=lambda opt, ev, tv, r=rv_obj: r,
                        max_retries=0,
                    )
                    self.assertNotEqual(res.final_state, CorrectiveState.CHECKPOINTED, f"{label} should never verify")
                    self.assertEqual(res.final_state, CorrectiveState.ESCALATED)
            finally:
                engine.close()
                store.close()

    def test_concurrency_lease_zero_duplicates_and_stale_reclaim_and_crash_recovery(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            db_path = Path(tmp) / "shared.sqlite"
            store = HermesStore(db_path)
            engine = CorrectiveExecutionEngine(store=store, evidence_root=Path(tmp) / "ev", lease_ttl_seconds=1.0)
            exec_count = 0
            lock = threading.Lock()
            barrier = threading.Barrier(6)

            def slow_exec(opt: CorrectiveOption, attempt: int) -> ExecutionEvidence:
                nonlocal exec_count
                with lock:
                    exec_count += 1
                time.sleep(0.15)
                return ExecutionEvidence([ToolInvocationRecord("edit", "patch", 0, "ok")], 0, "ok", ["src/calc.py"], commit_sha="b" * 40)

            def worker(idx: int) -> str:
                barrier.wait()
                res = engine.run_iteration(
                    task_id="concurrent-task",
                    project="Agent-PMO",
                    failure_summary="race check",
                    worker_id=f"worker-{idx}",
                    options=_three_distinct_options(),
                    execute_fn=slow_exec,
                    test_fn=lambda opt, ev: TestVerificationEvidence("unittest", 0, "Ran 2 tests\nOK", 2, 0, 1),
                    review_fn=lambda opt, ev, tv: IndependentReviewEvidence("gemini", True, "ok", reviewed_sha=ev.commit_sha),
                )
                return res.status

            try:
                with concurrent.futures.ThreadPoolExecutor(max_workers=6) as pool:
                    statuses = list(pool.map(worker, range(6)))
                self.assertEqual(exec_count, 1)
                self.assertEqual(statuses.count("checkpointed"), 1)
                self.assertEqual(statuses.count("already_leased"), 5)

                # Abandoned lease reclaimed with bumped fencing epoch
                t0 = time.time()
                ok1, ep1 = engine.ledger.acquire_lease("stale-task", "dead-worker", ttl_seconds=1.0, now_ts=t0)
                self.assertTrue(ok1)
                ok2, _ = engine.ledger.acquire_lease("stale-task", "other-worker", ttl_seconds=1.0, now_ts=t0 + 0.5)
                self.assertFalse(ok2)
                ok3, ep3 = engine.ledger.acquire_lease("stale-task", "recovery-worker", ttl_seconds=1.0, now_ts=t0 + 2.0)
                self.assertTrue(ok3)
                self.assertGreater(ep3, ep1)

                # Crash recovery across fresh engine instance on same SQLite file
                crash_id = engine.ledger.create_iteration(
                    task_id="crash-task",
                    project="Agent-PMO",
                    failure_summary="mid-run crash",
                    failure_fingerprint=compute_failure_fingerprint("mid-run crash"),
                )
                engine.ledger.transition(crash_id, CorrectiveState.PROPOSED, actor="hermes", reason="proposed")
                engine.ledger.transition(crash_id, CorrectiveState.RANKED, actor="hermes", reason="ranked")
                engine.ledger.transition(crash_id, CorrectiveState.SELECTED, actor="hermes", reason="selected")
                engine.ledger.transition(crash_id, CorrectiveState.EXECUTING, actor="hermes", reason="started")
                engine.ledger.record_failed_approach(
                    task_id="crash-task",
                    iteration_id=crash_id,
                    option_id="opt-1",
                    hypothesis_fingerprint=compute_hypothesis_fingerprint("old hypothesis"),
                    reason="process killed",
                )
                engine.ledger.acquire_lease("crash-task", "crashed-proc", ttl_seconds=0.5, now_ts=t0)
            finally:
                engine.close()
                store.close()

            # Reopen brand-new instance simulating process restart
            store2 = HermesStore(db_path)
            engine2 = CorrectiveExecutionEngine(store=store2, evidence_root=Path(tmp) / "ev", lease_ttl_seconds=0.5)
            try:
                recovered = engine2.recover_interrupted(now_ts=time.time() + 5.0)
                self.assertIn("crash-task", [r["task_id"] for r in recovered])
                prior_failed = engine2.ledger.list_failed_approaches("crash-task")
                self.assertEqual(len(prior_failed), 1)
                self.assertEqual(prior_failed[0]["option_id"], "opt-1")
            finally:
                engine2.close()
                store2.close()

    def test_two_consecutive_incomplete_iterations_trigger_infra_recovery_priority(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            store = HermesStore(Path(tmp) / "hermes.sqlite")
            engine = CorrectiveExecutionEngine(store=store, evidence_root=Path(tmp) / "ev")
            try:
                for i in range(2):
                    blocked_opts = [
                        _make_option(f"x{i}-1", "claude", f"Cause alpha {i}", ["do A"], external_blocker="ext A", requires_human_approval=True),
                        _make_option(f"x{i}-2", "gemini", f"Cause beta {i}", ["do B"], external_blocker="ext B", cost=1.0),
                        _make_option(f"x{i}-3", "codex", f"Cause gamma {i}", ["do C"], external_blocker="ext C", commands=["pip install pkg"]),
                    ]
                    engine.run_iteration(
                        task_id=f"inc-{i}",
                        project="AlphaProj",
                        failure_summary=f"incomplete {i}",
                        options=blocked_opts,
                        execute_fn=lambda opt, attempt: self.fail("unused"),
                        test_fn=lambda opt, ev: self.fail("unused"),
                        review_fn=lambda opt, ev, tv: self.fail("unused"),
                    )
                self.assertTrue(engine.requires_infrastructure_recovery("AlphaProj"))

                # Discretionary feature task is deferred
                deferred = engine.run_iteration(
                    task_id="feature-1",
                    project="AlphaProj",
                    task_kind="feature",
                    failure_summary="new discretionary feature",
                    options=_three_distinct_options(),
                    execute_fn=lambda opt, attempt: self.fail("must defer"),
                    test_fn=lambda opt, ev: self.fail("must defer"),
                    review_fn=lambda opt, ev, tv: self.fail("must defer"),
                )
                self.assertEqual(deferred.status, "deferred_for_infra_recovery")

                # Infrastructure recovery task is allowed and clears priority gate once checkpointed
                rec = engine.run_iteration(
                    task_id="infra-fix-1",
                    project="AlphaProj",
                    task_kind="infrastructure_recovery",
                    failure_summary="restore execution harness",
                    options=_three_distinct_options(),
                    execute_fn=lambda opt, attempt: ExecutionEvidence([ToolInvocationRecord("edit", "fix harness", 0, "ok")], 0, "ok", ["hermes/harness.py"], commit_sha="c" * 40),
                    test_fn=lambda opt, ev: TestVerificationEvidence("unittest", 0, "Ran 2 tests\nOK", 2, 0, 1),
                    review_fn=lambda opt, ev, tv: IndependentReviewEvidence("gemini", True, "recovered", reviewed_sha=ev.commit_sha),
                )
                self.assertEqual(rec.final_state, CorrectiveState.CHECKPOINTED)
                self.assertFalse(engine.requires_infrastructure_recovery("AlphaProj"))
            finally:
                engine.close()
                store.close()

    def test_three_consecutive_autonomous_iterations_real_git_openhands_and_unittest(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            origin_repo = Path(tmp) / "origin_repo"
            repo = Path(tmp) / "wt_task"
            origin_repo.mkdir()
            subprocess.run(["git", "init", "-q", str(origin_repo)], check=True)
            subprocess.run(["git", "-C", str(origin_repo), "config", "user.email", "test@example.com"], check=True)
            subprocess.run(["git", "-C", str(origin_repo), "config", "user.name", "Hermes Test"], check=True)
            (origin_repo / "math_ops.py").write_text(
                "def add(a, b):\n    return a - b\n\n"
                "def mul(a, b):\n    return a + b\n\n"
                "def sub(a, b):\n    return a + b\n",
                encoding="utf-8",
            )
            (origin_repo / "test_math_ops.py").write_text(
                "import unittest\nimport math_ops\n"
                "class T(unittest.TestCase):\n"
                "    def test_add(self): self.assertEqual(math_ops.add(2, 3), 5)\n"
                "    def test_mul(self): self.assertEqual(math_ops.mul(2, 3), 6)\n"
                "    def test_sub(self): self.assertEqual(math_ops.sub(5, 3), 2)\n",
                encoding="utf-8",
            )
            subprocess.run(["git", "-C", str(origin_repo), "add", "."], check=True)
            subprocess.run(["git", "-C", str(origin_repo), "commit", "-q", "-m", "initial buggy repo"], check=True)
            subprocess.run(["git", "-C", str(origin_repo), "worktree", "add", "-q", "-b", "task/math-fixes", str(repo)], check=True)

            policy = PolicyEngine(allowed_roots=[tmp], authorized_devices={"mac-studio"})
            store = HermesStore(Path(tmp) / "hermes.sqlite")
            run_ledger = Path(tmp) / "run_ledger.sqlite"
            engine = CorrectiveExecutionEngine(
                store=store,
                evidence_root=Path(tmp) / "ev",
                policy_engine=policy,
                allowed_roots=[tmp],
                run_ledger_path=run_ledger,
            )

            fixes = [
                ("fix-add", "return a - b", "return a + b", "test_add", "Addition subtracts operands instead of summing"),
                ("fix-mul", "def mul(a, b):\n    return a + b", "def mul(a, b):\n    return a * b", "test_mul", "Multiplication adds operands instead of multiplying"),
                ("fix-sub", "def sub(a, b):\n    return a + b", "def sub(a, b):\n    return a - b", "test_sub", "Subtraction adds operands instead of subtracting"),
            ]

            try:
                for idx, (task_id, old, new, test_name, root_cause) in enumerate(fixes, 1):
                    def make_adapter(old_s=old, new_s=new):
                        def sdk_runner(request, env, cwd, timeout, cancel_ev):
                            p = Path(cwd) / "math_ops.py"
                            txt = p.read_text(encoding="utf-8")
                            p.write_text(txt.replace(old_s, new_s, 1), encoding="utf-8")
                            return 0, json.dumps({
                                "summary": f"Patched math_ops.py for {new_s}",
                                "files_changed": ["math_ops.py"],
                                "tool_invocations": [{"tool": "file_edit", "args": {"path": "math_ops.py"}, "exit_code": 0}],
                            }), ""
                        return OpenHandsAdapter(sdk_runner=sdk_runner, policy_engine=policy, device_id="mac-studio")

                    adapter = make_adapter()
                    opts = [
                        _make_option(f"{task_id}-1", "openhands", root_cause, [f"Update {old} to {new} in math_ops.py"], target_paths=["math_ops.py"], prob=92, improvement=88, feasibility=92, time_eff=90, reversibility=95),
                        _make_option(f"{task_id}-2", "gemini", f"Wrapper guard needed before calling {test_name}", ["Wrap input casting helper"], target_paths=["math_ops.py"], prob=60, improvement=65, feasibility=75, time_eff=70, reversibility=80),
                        _make_option(f"{task_id}-3", "claude", f"Operator table lookup mismatch affecting {test_name}", ["Rewrite dispatch table for binary operators"], target_paths=["math_ops.py"], prob=70, improvement=72, feasibility=80, time_eff=75, reversibility=85),
                    ]

                    def exec_fn(opt: CorrectiveOption, attempt: int, ad=adapter) -> ExecutionEvidence:
                        r = ad.execute(opt.root_cause_hypothesis, project="Agent-PMO", cwd=str(repo), isolated_worktree=True)
                        subprocess.run(["git", "-C", str(repo), "add", "math_ops.py"], check=True)
                        subprocess.run(["git", "-C", str(repo), "commit", "-q", "-m", f"apply {opt.option_id}"], check=True)
                        sha = subprocess.check_output(["git", "-C", str(repo), "rev-parse", "HEAD"], text=True).strip()
                        return ExecutionEvidence(
                            tool_invocations=[ToolInvocationRecord(ti["tool"], json.dumps(ti.get("args", {})), ti["exit_code"], "ok") for ti in r.evidence.get("tool_invocations", [])],
                            exit_code=r.exit_code,
                            output=r.output,
                            source_changes=r.evidence.get("files_changed", []),
                            commit_sha=sha,
                        )

                    def test_fn(opt: CorrectiveOption, ev: ExecutionEvidence, tn=test_name) -> TestVerificationEvidence:
                        cmd = [sys.executable, "-B", "-m", "unittest", f"test_math_ops.T.{tn}", "-v"]
                        proc = subprocess.run(cmd, cwd=str(repo), capture_output=True, text=True)
                        out = (proc.stdout + "\n" + proc.stderr).strip()
                        return TestVerificationEvidence(" ".join(cmd), proc.returncode, out, passed_count=1 if proc.returncode == 0 else 0, failed_count=0 if proc.returncode == 0 else 1, baseline_test_count=1)

                    def review_fn(opt: CorrectiveOption, ev: ExecutionEvidence, tv: TestVerificationEvidence) -> IndependentReviewEvidence:
                        return IndependentReviewEvidence("claude", True, f"Verified commit {ev.commit_sha[:8]} via unittest", reviewed_sha=ev.commit_sha)

                    res = engine.run_iteration(
                        task_id=task_id,
                        project="Agent-PMO",
                        failure_summary=f"{test_name} failed",
                        options=opts,
                        execute_fn=exec_fn,
                        test_fn=test_fn,
                        review_fn=review_fn,
                    )
                    self.assertEqual(res.final_state, CorrectiveState.CHECKPOINTED, f"iteration {idx} failed: {res.error}")

                now_iso = "2030-01-01T00:00:00Z"
                self.assertEqual(failure_streak(run_ledger, workstream="Agent-PMO", now=now_iso), 0)
                stats = ledger_summary(run_ledger, workstream="Agent-PMO", now=now_iso, window_hours=24 * 365 * 10)
                self.assertEqual(stats["verified"], 3)
                ok_chain, chain_len, chain_errs = store.verify_audit_chain()
                self.assertTrue(ok_chain, chain_errs)
                self.assertGreaterEqual(chain_len, 3)
            finally:
                engine.close()
                store.close()

    def test_review_regressions_fenced_lease_memory_db_nan_paths_commands_aliases_and_hook(self) -> None:
        from hermes.aeil import AEILGate, AEILStageResult
        from hermes.corrective import LeaseLostError
        from hermes.execution.evidence import parse_test_count

        # 1. Shared :memory: HermesStore holds corrective_iterations in same DB
        with tempfile.TemporaryDirectory() as mem_tmp:
            mem_store = HermesStore(":memory:")
            mem_engine = CorrectiveExecutionEngine(store=mem_store, evidence_root=Path(mem_tmp))
            try:
                tables = {r[0] for r in mem_store._conn.execute("SELECT name FROM sqlite_master WHERE type='table'").fetchall()}
                self.assertIn("corrective_iterations", tables)
            finally:
                mem_engine.close()
                mem_store.close()

        # 2. Fenced lease epoch prevents split-brain checkpoint overwrite and failed_approaches poisoning
        with tempfile.TemporaryDirectory() as tmp:
            store = HermesStore(Path(tmp) / "fence.sqlite")
            engine = CorrectiveExecutionEngine(store=store, evidence_root=Path(tmp) / "ev", lease_ttl_seconds=0.1)
            try:
                it_id = engine.ledger.create_iteration(
                    task_id="fence-task",
                    project="Agent-PMO",
                    failure_summary="race",
                    failure_fingerprint=compute_failure_fingerprint("race"),
                )
                ok1, ep1 = engine.ledger.acquire_lease("fence-task", "worker-a", ttl_seconds=0.1, now_ts=10.0)
                ok2, ep2 = engine.ledger.acquire_lease("fence-task", "worker-b", ttl_seconds=1.0, now_ts=10.5)
                self.assertTrue(ok1 and ok2 and ep2 > ep1)
                with self.assertRaises(LeaseLostError):
                    engine.ledger.transition(
                        it_id,
                        CorrectiveState.PROPOSED,
                        actor="worker-a",
                        reason="stale write",
                        lease_task_id="fence-task",
                        lease_owner="worker-a",
                        lease_epoch=ep1,
                        now_ts=10.6,
                    )
                with self.assertRaises(LeaseLostError):
                    engine.ledger.record_failed_approach(
                        task_id="fence-task",
                        iteration_id=it_id,
                        option_id="opt-1",
                        hypothesis_fingerprint="fp-stale",
                        reason="stale failure",
                        lease_task_id="fence-task",
                        lease_owner="worker-a",
                        lease_epoch=ep1,
                        now_ts=10.6,
                    )
                self.assertEqual(engine.ledger.list_failed_approaches("fence-task"), [])

                # auto_heartbeat=False: worker sleeping past TTL must fail with lease_lost
                def slow_steal(opt, attempt):
                    time.sleep(0.2)
                    engine.ledger.acquire_lease("fence-run", "worker-b", ttl_seconds=5.0, now_ts=time.time() + 1.0)
                    return ExecutionEvidence([ToolInvocationRecord("edit", "x", 0, "ok")], 0, "ok", ["a.py"], commit_sha="d" * 40)

                res_lost = engine.run_iteration(
                    task_id="fence-run",
                    project="FenceProj",
                    failure_summary="stale lease",
                    worker_id="worker-a",
                    options=_three_distinct_options(),
                    execute_fn=slow_steal,
                    test_fn=lambda opt, ev: TestVerificationEvidence("unittest", 0, "Ran 1 test\nOK", 1, 0, 1),
                    review_fn=lambda opt, ev, tv: IndependentReviewEvidence("gemini", True, "ok", reviewed_sha=ev.commit_sha),
                    auto_heartbeat=False,
                )
                self.assertEqual(res_lost.status, "lease_lost")
                self.assertEqual(res_lost.manifest_sha256, "")

                # Stale worker returning a failing ExecutionEvidence must NOT poison failed_approaches
                def slow_fail_steal(opt, attempt):
                    time.sleep(0.2)
                    engine.ledger.acquire_lease("fence-fail-run", "worker-b", ttl_seconds=5.0, now_ts=time.time() + 1.0)
                    return ExecutionEvidence([ToolInvocationRecord("edit", "x", 1, "boom")], 1, "boom", ["a.py"], commit_sha="e" * 40)

                res_fail_lost = engine.run_iteration(
                    task_id="fence-fail-run",
                    project="FenceFailProj",
                    failure_summary="stale failing lease",
                    worker_id="worker-a",
                    options=_three_distinct_options(),
                    execute_fn=slow_fail_steal,
                    test_fn=lambda opt, ev: TestVerificationEvidence("unittest", 0, "Ran 1 test\nOK", 1, 0, 1),
                    review_fn=lambda opt, ev, tv: IndependentReviewEvidence("gemini", True, "ok", reviewed_sha=ev.commit_sha),
                    auto_heartbeat=False,
                )
                self.assertEqual(res_fail_lost.status, "lease_lost")
                self.assertEqual(engine.ledger.list_failed_approaches("fence-fail-run"), [])
            finally:
                engine.close()
                store.close()

        # 3. NaN/negative cost, backslash traversal, secret files, and command bypasses rejected
        with tempfile.TemporaryDirectory() as allowed:
            for bad_opt in (
                _make_option("nan-cost", "claude", "NaN cost bypass test", ["edit a.py"], cost=float("nan")),
                _make_option("neg-cost", "claude", "Neg cost bypass test", ["edit a.py"], cost=-1.0),
                _make_option("bslash", "claude", "Backslash path bypass", ["edit file"], target_paths=[r"..\..\secret.txt"]),
                _make_option("envrc", "claude", "Dotenvrc secret access", ["read envrc"], target_paths=[".envrc"]),
                _make_option("ssh", "claude", "SSH key access", ["read ssh"], target_paths=[".ssh/id_ed25519"]),
                _make_option("aws", "claude", "AWS creds access", ["read aws"], target_paths=[".aws/credentials"]),
                _make_option("gitc", "claude", "git -C push main", ["git -C repo push origin main"], commands=["git -C repo push origin main"]),
                _make_option("mpip", "claude", "python3 -m pip install", ["python3 -m pip install evil"], commands=["python3 -m pip install evil"]),
                _make_option("yolo", "claude", "yolo flag bypass", ["run --yolo"], commands=["run --yolo"]),
            ):
                elig, _ = evaluate_option_eligibility(bad_opt, allowed_roots=[allowed])
                self.assertFalse(elig, f"{bad_opt.option_id} must be ineligible")
            nan_ranked = score_and_rank_options([_make_option("nan-score", "claude", "NaN score test", ["a"], prob=float("nan"))])
            self.assertEqual(nan_ranked[0]["dimensions"]["probability_of_resolving"], 0.0)

        # 4. Family aliases, versioned models, and missing reviewed_sha rejected
        self.assertFalse(IndependentReviewEvidence("ag", True, "ok", "a" * 40).validate(implementer_agent="gemini", expected_sha="a" * 40)[0])
        self.assertFalse(IndependentReviewEvidence("gpt-5", True, "ok", "a" * 40).validate(implementer_agent="codex", expected_sha="a" * 40)[0])
        self.assertFalse(IndependentReviewEvidence("claude", True, "ok", "").validate(implementer_agent="codex", expected_sha="a" * 40)[0])

        # 5. parse_test_count catches errors=2, skipped-only (even with prose 'passed'), and mismatched counts
        self.assertEqual(parse_test_count("Ran 2 tests\nFAILED (failures=0, errors=2)"), (2, 2))
        self.assertEqual(parse_test_count("Ran 3 tests\n\nOK (skipped=3)"), (0, 0))
        self.assertEqual(parse_test_count("Ran 3 tests\n\nOK (skipped=3)\nnote: passed lint earlier"), (0, 0))
        self.assertFalse(TestVerificationEvidence("unittest", 0, "Ran 2 tests in 0.01s\n\nOK", passed_count=5, failed_count=0, baseline_test_count=1).validate()[0])

        # 6. Raising corrective_hook never leaves AEILGate attempt stuck 'running'; healthy in-flight tasks do not trip infra recovery
        with tempfile.TemporaryDirectory() as tmp:
            store = HermesStore(Path(tmp) / "hook.sqlite")
            engine = CorrectiveExecutionEngine(store=store, evidence_root=Path(tmp) / "ev")
            try:
                gate = AEILGate(
                    store=store,
                    evidence_root=Path(tmp) / "aeil_ev",
                    implement_fn=lambda i, fb: AEILStageResult(False, "fail"),
                    test_fn=lambda i, im: AEILStageResult(False, "unused"),
                    audit_fn=lambda i, im, t: AEILStageResult(False, "unused"),
                    max_attempts=1,
                    corrective_hook=lambda jk, it, err: (_ for _ in ()).throw(RuntimeError("hook boom")),
                )
                out = gate.run(job_key="hook-test", project="Agent-PMO")
                self.assertEqual(out["status"], "blocked")
                attempts = store.list_aeil_attempts("hook-test")
                self.assertEqual(attempts[0]["status"], "rejected")

                # Two healthy in-flight iterations must NOT trigger requires_infrastructure_recovery
                for k in range(2):
                    cid = engine.ledger.create_iteration(task_id=f"live-{k}", project="LiveProj", failure_summary="x", failure_fingerprint=f"fp{k}")
                    engine.ledger.transition(cid, CorrectiveState.PROPOSED, actor="hermes", reason="in flight")
                self.assertFalse(engine.requires_infrastructure_recovery("LiveProj"))
            finally:
                engine.close()
                store.close()


if __name__ == "__main__":
    unittest.main()
