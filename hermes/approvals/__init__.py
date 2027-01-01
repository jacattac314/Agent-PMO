"""Canonical Hermes approvals layer (policy-bound CLI + WebAuthn/Face ID approval gates)."""

from hermes.approvals.decision import (
    DecisionError,
    approve_and_merge_task,
    discard_task_branch,
    list_live_hermes_branches,
    list_pending_runs,
)
from hermes.approvals.gate import (
    ApprovalDecision,
    build_approval_record,
    evaluate_merge_policy,
    request_cli_approval,
)

__all__ = [
    "ApprovalDecision",
    "DecisionError",
    "approve_and_merge_task",
    "build_approval_record",
    "discard_task_branch",
    "evaluate_merge_policy",
    "list_live_hermes_branches",
    "list_pending_runs",
    "request_cli_approval",
]
