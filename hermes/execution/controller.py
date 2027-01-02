"""Unified AEIL Autonomous Execution Controller: queue, isolated worktrees, corrective loop, evidence gate, watchdog."""
from __future__ import annotations

import shlex
import threading
import time
from pathlib import Path
from typing import Any, Callable

from .agents import (
    AgentRunResult,
    discover_available_agents,
    invoke_cli_agent,
    normalize_agent_family,
)
from .db import ControllerDB
from .evidence import (
    IndependentReviewResult,
    TestExecutionResult,
    evaluate_evidence_gate,
    make_agy_review_fn,
    run_regression_tests,
)
from .policy import check_task_authorization
from .preflight import probe_execution_sandbox
from .provenance import dispatch_context
from .watchdog import DEFAULT_STALL_TIMEOUT_SECONDS, ExecutionWatchdog
from .worktrees import (
    WorktreeSpec,
    commit_worktree_changes,
    create_task_worktree,
    inspect_worktree_diff,
    original_tests,
    remove_task_worktree,
)
from hermes.policy.execution import TransitionConflict

DISTINCT_STRATEGIES = [
    "initial_implementation",
    "corrective_targeted_root_cause_fix",
    "corrective_alternative_design_fix",
]


def select_distinct_strategy(history: list[str], corrective_attempts: int) -> str:
    """Choose a distinct execution strategy; never repeat an already-failed corrective strategy."""
    if corrective_attempts == 0:
        return DISTINCT_STRATEGIES[0]
    for candidate in DISTINCT_STRATEGIES[1:]:
        if candidate not in history:
            return candidate
    return f"corrective_strategy_{corrective_attempts + 1}"


class HermesExecutionController:
    """Autonomous AEIL execution controller reusing Hermes policy, SQLite WAL, and isolated Git worktrees.

    Runs on-demand (`run_once`) or in a stoppable foreground loop (`run_loop`). Does NOT install any background daemon.
    """

    def __init__(
        self,
        db: ControllerDB | None = None,
        *,
        allowed_roots: list[Path] | None = None,
        stall_timeout_seconds: float = DEFAULT_STALL_TIMEOUT_SECONDS,
        agent_executor: Callable[[str, str, Path, dict[str, Any]], AgentRunResult] | None = None,
        review_fn: Callable[..., IndependentReviewResult] | None = None,
        use_agy_auditor: bool = False,
        use_agy_shared_server: bool = False,
        agy_audit_runner: Callable[[list[str], Path, int], tuple[int, str, str]] | None = None,
    ) -> None:
        self.db = db or ControllerDB()
        self.allowed_roots = allowed_roots
        self.watchdog = ExecutionWatchdog(self.db, stall_timeout_seconds=stall_timeout_seconds)
        self.agent_executor = agent_executor
        self.review_fn = review_fn
        self.use_agy_auditor = use_agy_auditor
        self.use_agy_shared_server = use_agy_shared_server
        self.agy_audit_runner = agy_audit_runner
        self._stop_event = threading.Event()

    def submit_task(
        self,
        *,
        project_name: str,
        repo_path: str | Path,
        title: str,
        description: str = "",
        acceptance_criteria: str = "",
        test_command: str = "",
        assigned_agent: str = "auto",
        reviewer_agent: str = "independent",
        source: str = "manual",
        priority: int = 100,
        max_corrective_attempts: int = 2,
    ) -> tuple[dict[str, Any], bool]:
        denial = check_task_authorization(
            repo_path=repo_path,
            title=title,
            description=description,
            acceptance_criteria=acceptance_criteria,
            test_command=test_command,
            allowed_roots=self.allowed_roots,
        )
        return self.db.enqueue_task(
            project_name=project_name,
            repo_path=str(repo_path),
            title=title,
            description=description,
            acceptance_criteria=acceptance_criteria,
            test_command=test_command,
            assigned_agent=assigned_agent,
            reviewer_agent=reviewer_agent,
            source=source,
            priority=priority,
            max_corrective_attempts=max_corrective_attempts,
            status="approval_required" if denial else "queued",
            approved=denial is None,
            approval_reason=denial,
        )

    def _choose_agent(self, requested: str) -> str:
        req = (requested or "auto").strip().lower()
        if req and req != "auto":
            return req
        avail = discover_available_agents()
        for preferred in ("codex", "claude", "local"):  # Antigravity and Gemini only plan and review
            if avail.get(preferred, {}).get("available"):
                return preferred
        return "codex"

    def _continuation(self, task: dict[str, Any], agent: str) -> str | None:
        """Conversation IDs belong to one provider, not the task's next worker."""
        previous = next(
            (r for r in self.db.list_executions(task_id=task["id"]) if r["attempt_no"] < task["attempt_count"]),
            None,
        )
        if previous and previous["agent"] == agent:
            return previous["conversation_id"]
        return None

    def _build_prompt(
        self,
        task: dict[str, Any],
        strategy: str,
        pending_correctives: list[dict[str, Any]],
    ) -> str:
        lines = [
            f"Task ID: {task['id']}",
            f"Project: {task['project_name']}",
            f"Title: {task['title']}",
            f"Strategy: {strategy}",
        ]
        if task.get("description"):
            lines.append(f"Description:\n{task['description']}")
        if task.get("acceptance_criteria"):
            lines.append(f"Acceptance criteria:\n{task['acceptance_criteria']}")
        if task.get("test_command"):
            lines.append(f"Verification command: {task['test_command']}")
        if pending_correctives:
            lines.append("MANDATORY CORRECTIVE ACTIONS FROM PRIOR ATTEMPTS:")
            for idx, ca in enumerate(pending_correctives, 1):
                lines.append(f"{idx}. Root cause: {ca['root_cause']} | Required strategy: {ca['strategy']}")
        lines.append(
            "Make actual functional code changes inside this isolated worktree so all tests pass. "
            "Do not change, skip or delete existing tests: the original ones are run again afterwards. "
            "Add new tests instead. Do not push, and do not touch main."
        )
        return "\n\n".join(lines)

    def _execute_single_attempt(
        self,
        task: dict[str, Any],
        *,
        baseline_test_count: int = 0,
        timeout: int = 180,
    ) -> dict[str, Any]:
        # Re-verify authorization before touching disk or invoking any agent
        denial = check_task_authorization(
            repo_path=task["repo_path"],
            title=task["title"],
            description=task["description"],
            acceptance_criteria=task["acceptance_criteria"],
            test_command=task["test_command"],
            allowed_roots=self.allowed_roots,
        )
        if denial:
            updated = self.db.update_task(
                task["id"],
                expected_attempt=task["attempt_count"],
                status="approval_required",
                approved=False,
                approval_reason=denial,
                last_error=denial,
            )
            return {"task": updated, "verified": False, "blocked": True, "reason": denial}

        # Mandatory corrective-action retrieval before dispatch
        pending_correctives = self.db.list_corrective_actions(task_id=task["id"], status="pending")
        history = list(task.get("strategy_history") or [])
        corrective_attempts = int(task.get("corrective_attempts") or 0)
        strategy = select_distinct_strategy(history, corrective_attempts)
        history.append(strategy)

        agent = self._choose_agent(task["assigned_agent"])
        attempt_no = int(task["attempt_count"])
        execution = self.db.create_execution(
            task_id=task["id"],
            attempt_no=attempt_no,
            agent=agent,
            strategy=strategy,
        )
        run_id = execution["run_id"]
        spec: WorktreeSpec | None = None
        keep_worktree = False

        try:
            spec = create_task_worktree(Path(task["repo_path"]), task["id"], attempt_no)
            self.db.update_task(
                task["id"],
                expected_attempt=attempt_no,
                worktree_path=str(spec.worktree_dir),
                branch_name=spec.branch_name,
                base_commit=spec.base_commit,
                strategy_history=history,
            )
            self.db.touch_execution_heartbeat(run_id)

            prompt = self._build_prompt(task, strategy, pending_correctives)
            prior_conv_id = self._continuation(task, agent)
            if prior_conv_id != task.get("agent_conversation_id"):
                self.db.update_task(task["id"], expected_attempt=attempt_no, agent_conversation_id=prior_conv_id)
            effort = "high" if corrective_attempts > 0 else "medium"
            context = {
                "task": task,
                "run_id": run_id,
                "attempt_no": attempt_no,
                "corrective_attempts": corrective_attempts,
                "strategy": strategy,
                "pending_correctives": pending_correctives,
                "worktree": spec,
                "conversation_id": prior_conv_id,
                "effort": effort,
                "heartbeat": lambda pid=None: self.db.touch_execution_heartbeat(run_id, worker_pid=pid),
            }

            self.db.record_dispatch_context(run_id, dispatch_context(
                agent=agent, strategy=strategy, effort=effort, timeout=timeout,
                reviewer=task["reviewer_agent"], automatic_auditor=self.use_agy_auditor,
                shared_server=self.use_agy_shared_server, injected_executor=self.agent_executor is not None,
                resumed=bool(prior_conv_id), base_commit=spec.base_commit,
                prompt=prompt, test_command=task["test_command"],
            ))

            if self.agent_executor is not None:
                agent_res = self.agent_executor(agent, prompt, spec.worktree_dir, context)
            else:
                agent_res = invoke_cli_agent(
                    agent,
                    prompt,
                    spec.worktree_dir,
                    timeout=timeout,
                    conversation_id=prior_conv_id,
                    effort=effort,
                    use_shared_server=self.use_agy_shared_server,
                    on_heartbeat=lambda pid: self.db.touch_execution_heartbeat(run_id, worker_pid=pid),
                )
            self.db.touch_execution_heartbeat(run_id)  # also forgets the agent's process, which has exited
            next_conv_id = agent_res.conversation_id or prior_conv_id
            if next_conv_id and next_conv_id != prior_conv_id:
                self.db.update_task(task["id"], expected_attempt=attempt_no, agent_conversation_id=next_conv_id)

            # Independently execute real regression tests inside the isolated worktree
            test_res = run_regression_tests(spec.worktree_dir, task["test_command"], timeout=timeout)
            changed_files, _ = inspect_worktree_diff(spec)

            commit_sha: str | None = None
            if changed_files and test_res.passed and agent_res.ok:
                commit_sha = commit_worktree_changes(
                    spec,
                    f"Hermes [{task['id']}] {task['title'][:64]} ({strategy})",
                )

            original_res: TestExecutionResult | None = None
            if commit_sha:
                with original_tests(spec.worktree_dir, spec.base_commit, commit_sha, shlex.split(task["test_command"])) as swapped:
                    if swapped:
                        self.db.touch_execution_heartbeat(run_id)
                        original_res = run_regression_tests(spec.worktree_dir, task["test_command"], timeout=timeout)
            self.db.touch_execution_heartbeat(run_id)

            blocked_check = next((r for r in (test_res, original_res)
                                  if r is not None and r.environment_blocked), None)
            if blocked_check is not None:
                self.db.finish_execution(
                    run_id, status="interrupted", test_exit_code=127, test_count=0,
                    test_summary=blocked_check.summary, error=blocked_check.summary,
                    evidence_reasons=[blocked_check.summary], environment_blocked=True,
                )
                return {"task": self.db.get_task(task["id"]), "verified": False,
                        "blocked_environment": True, "reason": blocked_check.summary}
            if pending_correctives:
                self.db.mark_corrective_actions(task["id"], "consumed", expected_attempt=attempt_no)

            effective_review_fn = self.review_fn
            req_reviewer = (task.get("reviewer_agent") or "").strip().lower()
            wants_agy_audit = req_reviewer in ("antigravity", "agy") or (
                self.use_agy_auditor and normalize_agent_family(agent) != "antigravity"
            )
            if effective_review_fn is None and wants_agy_audit:
                effective_review_fn = make_agy_review_fn(
                    spec.worktree_dir,
                    effort="high",
                    timeout=min(timeout, 120),
                    use_shared_server=self.use_agy_shared_server,
                    runner=self.agy_audit_runner,
                )
            effective_reviewer = "antigravity" if (self.use_agy_auditor and req_reviewer in ("", "independent", "auto") and normalize_agent_family(agent) != "antigravity") else task["reviewer_agent"]

            verdict = evaluate_evidence_gate(
                spec=spec,
                worker_agent=agent,
                reviewer_agent=effective_reviewer,
                commit_sha=commit_sha,
                test_result=test_res,
                baseline_test_count=baseline_test_count,
                original_test_result=original_res,
                review_fn=effective_review_fn,
            )

            if not agent_res.ok:
                verdict.passed = False
                verdict.reasons.insert(0, f"Agent @{agent} failed: {agent_res.error or 'non-zero exit'}")

            if verdict.passed and commit_sha:
                fin_exec = self.db.finish_execution(
                    run_id,
                    status="verified",
                    changed_files=verdict.changed_files,
                    diff_stat=verdict.diff_stat,
                    test_exit_code=test_res.exit_code,
                    test_count=test_res.test_count,
                    test_summary=test_res.summary,
                    test_output=test_res.output,
                    commit_sha=commit_sha,
                    review_approved=bool(verdict.review_result and verdict.review_result.approved),
                    review_notes=verdict.review_result.notes if verdict.review_result else "",
                    reviewer=verdict.review_result.reviewer if verdict.review_result else None,
                    review_commit=verdict.commit_sha,
                    evidence_gate_passed=True,
                    evidence_reasons=[],
                    conversation_id=next_conv_id,
                    trace_events=agent_res.trace_events,
                )
                keep_worktree = True
                updated_task = self.db.get_task(task["id"])
                return {"task": updated_task, "execution": fin_exec, "verdict": verdict, "verified": True}

            # Evidence Gate or Agent failed -> record exact root cause & schedule distinct corrective attempt or escalate
            root_cause = "; ".join(verdict.reasons) or "Evidence gate failed"
            fin_exec = self.db.finish_execution(
                run_id,
                status="failed",
                changed_files=verdict.changed_files,
                diff_stat=verdict.diff_stat,
                test_exit_code=test_res.exit_code,
                test_count=test_res.test_count,
                test_summary=test_res.summary,
                test_output=test_res.output,
                commit_sha=commit_sha,
                review_approved=bool(verdict.review_result and verdict.review_result.approved),
                review_notes=verdict.review_result.notes if verdict.review_result else "",
                reviewer=verdict.review_result.reviewer if verdict.review_result else None,
                review_commit=verdict.commit_sha,
                evidence_gate_passed=False,
                evidence_reasons=verdict.reasons,
                conversation_id=next_conv_id,
                trace_events=agent_res.trace_events,
                error=root_cause,
            )

            return {"execution": fin_exec, "verdict": verdict, **self._retry_or_escalate(task, run_id, history, root_cause)}
        finally:
            if spec is not None and not keep_worktree:
                remove_task_worktree(spec, delete_branch=True)

    def _retry_or_escalate(self, task: dict[str, Any], run_id: str | None, history: list[str], root_cause: str) -> dict[str, Any]:
        next_strategy = select_distinct_strategy(history, int(task["corrective_attempts"]) + 1)
        updated_task = self.db.recover_attempt(
            task["id"],
            expected_attempt=task["attempt_count"],
            run_id=run_id,
            reason=root_cause,
            strategy=next_strategy,
            history=history,
        )
        return {
            "task": updated_task,
            "verified": False,
            "retry_scheduled": updated_task["status"] == "queued",
            "escalated": updated_task["status"] == "escalated",
        }

    def _record_crash(self, old_task: dict[str, Any], exc: Exception) -> dict[str, Any]:
        """Do not let an old worker's failure overwrite a newly claimed attempt."""
        task_id, attempt = old_task["id"], old_task["attempt_count"]
        reason = f"The attempt stopped with {type(exc).__name__}: {exc}"[:600]
        task = self.db.get_task(task_id)
        if task is None or task["status"] != "running" or task["attempt_count"] != attempt:
            return {"task": task, "verified": False}
        run_id = None
        try:
            for run in self.db.list_executions(task_id=task_id):
                if run["attempt_no"] != attempt:
                    continue
                run_id = run["run_id"]
                if run["status"] == "running":
                    self.db.finish_execution(run_id, status="failed", error=reason, evidence_reasons=[reason])
                break
            return self._retry_or_escalate(task, run_id, list(task.get("strategy_history") or []), reason)
        except TransitionConflict:
            return {"task": self.db.get_task(task_id), "verified": False}

    def run_once(self, *, task_id: str | None = None, baseline_test_count: int = 0, run_corrective_loop: bool = True) -> dict[str, Any]:
        """Run one watchdog sweep and execute the next eligible queued task through its bounded AEIL loop."""
        self.db.record_controller_heartbeat(status="running", note="Executing tick")
        wd = self.watchdog.sweep()
        # A missing sandbox is a host blocker, not a failed coding attempt.
        # Do not claim a task or consume corrective actions until it can run.
        candidate = self.db.get_task(task_id) if task_id else next(
            iter(self.db.list_tasks(status="queued", limit=1)), None
        )
        if not candidate or candidate["status"] != "queued" or not candidate["approved"]:
            self.db.record_controller_heartbeat(status="idle", note="No queued tasks")
            return {"status": "idle", "watchdog": wd, "attempts": []}
        readiness = probe_execution_sandbox()
        if not readiness["ready"]:
            self.db.record_controller_heartbeat(status="idle", note=readiness["reason"])
            return {"status": "blocked_environment", "task": candidate,
                    "readiness": readiness, "watchdog": wd, "attempts": []}
        claimed = self.db.claim_next_queued_task(task_id=task_id)
        if claimed is None:
            self.db.record_controller_heartbeat(status="idle", note="No queued tasks")
            return {"status": "idle", "watchdog": wd, "attempts": []}

        attempts: list[dict[str, Any]] = []
        current: dict[str, Any] | None = claimed
        while current is not None:
            try:
                res = self._execute_single_attempt(current, baseline_test_count=baseline_test_count)
            except Exception as exc:  # noqa: BLE001 - recorded on the task
                res = self._record_crash(current, exc)
            attempts.append(res)
            if res.get("blocked_environment"):
                self.db.record_controller_heartbeat(status="idle", note=res["reason"])
                return {"status": "blocked_environment", "task": res["task"],
                        "readiness": {"ready": False, "reason": res["reason"]},
                        "watchdog": wd, "attempts": attempts}
            if not run_corrective_loop or not res.get("retry_scheduled"):
                break
            readiness = probe_execution_sandbox()
            if not readiness["ready"]:
                self.db.record_controller_heartbeat(status="idle", note=readiness["reason"])
                return {"status": "blocked_environment", "task": self.db.get_task(claimed["id"]),
                        "readiness": readiness, "watchdog": wd, "attempts": attempts}
            current = self.db.claim_next_queued_task(task_id=claimed["id"])

        final_task = self.db.get_task(claimed["id"])
        self.db.record_controller_heartbeat(
            status="idle",
            note=f"Finished {claimed['id']} -> {final_task['status'] if final_task else 'unknown'}",
        )
        return {"status": final_task["status"] if final_task else "unknown", "task": final_task, "watchdog": wd, "attempts": attempts}

    def run_loop(self, *, poll_seconds: float = 5.0, max_ticks: int | None = None) -> None:
        """Foreground stoppable controller loop (never installs a background service)."""
        self._stop_event.clear()
        self.watchdog.recover_on_restart()
        self.db.record_controller_heartbeat(status="running", note="Foreground loop started")
        ticks = 0
        try:
            while not self._stop_event.is_set():
                self.run_once()
                ticks += 1
                if max_ticks is not None and ticks >= max_ticks:
                    break
                self._stop_event.wait(timeout=poll_seconds)
        finally:
            self.db.record_controller_heartbeat(status="stopped", note="Foreground loop stopped")

    def request_stop(self) -> None:
        self._stop_event.set()
