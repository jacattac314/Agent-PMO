"""Canonical Hermes approvals layer (policy-bound CLI + WebAuthn/Face ID approval gates)."""

from hermes.approvals.gate import (
    ApprovalDecision,
    build_approval_record,
    evaluate_merge_policy,
    request_cli_approval,
)

__all__ = [
    "ApprovalDecision",
    "build_approval_record",
    "evaluate_merge_policy",
    "request_cli_approval",
]
