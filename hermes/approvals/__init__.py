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
from hermes.approvals.slack import (
    SlackNonceStore,
    build_slack_approval_card,
    handle_slack_interaction,
    sign_challenge_token,
    verify_challenge_token,
    verify_slack_signature,
)

__all__ = [
    "ApprovalDecision",
    "DecisionError",
    "SlackNonceStore",
    "approve_and_merge_task",
    "build_approval_record",
    "build_slack_approval_card",
    "discard_task_branch",
    "evaluate_merge_policy",
    "handle_slack_interaction",
    "list_live_hermes_branches",
    "list_pending_runs",
    "request_cli_approval",
    "sign_challenge_token",
    "verify_challenge_token",
    "verify_slack_signature",
]
