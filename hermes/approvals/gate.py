"""Policy-bound human approval gate for merging verified worktrees."""

from __future__ import annotations

import datetime as dt
import sys
import uuid
from dataclasses import dataclass
from pathlib import Path
from typing import Any, Callable

from hermes.policy.engine import Decision, PolicyEngine, PolicyRequest


@dataclass(frozen=True)
class ApprovalDecision:
    approved: bool
    actor: str
    approval_id: str
    reason: str


def evaluate_merge_policy(
    *,
    project: str,
    repo_path: Path,
    device: str = "local",
    actor: str = "operator",
) -> tuple[Decision, str]:
    """Evaluate `worktree_merge` via PolicyEngine outside any agent."""
    engine = PolicyEngine(allowed_roots=[repo_path.resolve().parent, repo_path.resolve()])
    res = engine.evaluate(
        PolicyRequest(
            action="worktree_merge",
            project=project,
            device=device,
            project_path=str(repo_path.resolve()),
            actor=actor,
        )
    )
    return res.decision, res.reason


def request_cli_approval(
    *,
    mode: str,
    worktree_branch: str,
    diff_stat: str,
    tests_run: int | None = None,
    actor: str = "operator",
    input_fn: Callable[[str], str] | None = None,
) -> ApprovalDecision:
    """Resolve human approval for a verified worktree merge.

    Modes:
      - `no`: never merge (keep or discard worktree).
      - `yes`: explicit operator CLI flag `--approve yes` (non-interactive approval).
      - `prompt`: interactive y/N confirmation from stdin.
    """
    decision_id = f"apr-{uuid.uuid4().hex[:10]}"
    norm = (mode or "prompt").strip().lower()
    if norm == "no":
        return ApprovalDecision(approved=False, actor=actor, approval_id=decision_id, reason="operator selected --approve no")
    if norm == "yes":
        return ApprovalDecision(approved=True, actor=actor, approval_id=decision_id, reason="explicit --approve yes")
    if norm != "prompt":
        return ApprovalDecision(approved=False, actor=actor, approval_id=decision_id, reason=f"unknown approval mode '{mode}'")

    ask = input_fn or (lambda prompt: input(prompt) if sys.stdin.isatty() else "n")
    summary = diff_stat or "(no diff stat)"
    if tests_run is not None:
        seen = f"{tests_run} test{'s' if tests_run != 1 else ''} passed" if tests_run else "no tests were counted, so read the change closely"
        summary = f"{summary}\nChecks: {seen}"
    answer = ask(f"\nApprove & Merge {worktree_branch}?\n{summary}\nType 'yes' to merge [y/N]: ").strip().lower()
    if answer in ("y", "yes"):
        return ApprovalDecision(approved=True, actor=actor, approval_id=decision_id, reason="operator confirmed at prompt")
    return ApprovalDecision(approved=False, actor=actor, approval_id=decision_id, reason="operator declined at prompt")


def build_approval_record(
    decision: ApprovalDecision,
    *,
    job_id: str,
    project: str,
    action: str = "worktree_merge",
    ttl_seconds: int = 300,
) -> dict[str, Any]:
    """Produce a structured approval record compatible with `PolicyEngine.validate_approval`."""
    now = dt.datetime.now(dt.timezone.utc)
    return {
        "approval_id": decision.approval_id,
        "job_id": job_id,
        "project": project,
        "action": action,
        "actor": decision.actor,
        "decision": "approved" if decision.approved else "denied",
        "expires_at": (now + dt.timedelta(seconds=ttl_seconds)).isoformat(),
    }
