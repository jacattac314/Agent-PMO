"""Canonical Hermes policy package (engine + execution guardrails + governed actions + optional Rego)."""

from hermes.policy.actions import (
    ACTION_REGISTRY,
    ActionDecision,
    ActionProposal,
    ActionTypeSpec,
    evaluate_action,
    is_agent_or_automation_actor,
)
from hermes.policy.engine import (
    AGENT_ACTORS,
    LOW_RISK_ACTIONS,
    SENSITIVE_ACTIONS,
    Decision,
    Job,
    PolicyEngine,
    PolicyRequest,
    PolicyResult,
    State,
    resolve_project_by_name,
    validate_project_path,
)
from hermes.policy.guardrails import (
    FORBIDDEN_CLI_FLAGS,
    STRIP_ENV_KEYS,
    check_task_authorization,
    clean_subprocess_env,
    get_allowed_roots,
    is_repo_authorized,
)
from hermes.policy.rego import RegoPolicyEvaluator, policy_request_to_input

__all__ = [
    "ACTION_REGISTRY",
    "AGENT_ACTORS",
    "ActionDecision",
    "ActionProposal",
    "ActionTypeSpec",
    "Decision",
    "FORBIDDEN_CLI_FLAGS",
    "Job",
    "LOW_RISK_ACTIONS",
    "PolicyEngine",
    "PolicyRequest",
    "PolicyResult",
    "RegoPolicyEvaluator",
    "SENSITIVE_ACTIONS",
    "STRIP_ENV_KEYS",
    "State",
    "check_task_authorization",
    "clean_subprocess_env",
    "evaluate_action",
    "get_allowed_roots",
    "is_agent_or_automation_actor",
    "is_repo_authorized",
    "policy_request_to_input",
    "resolve_project_by_name",
    "validate_project_path",
]
