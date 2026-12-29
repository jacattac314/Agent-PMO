"""Palantir-style Governed Action Types with deterministic risk tiers and preconditions.

Agents never mutate repository state directly: every transition (`CreateWorktree`,
`RunConfinedAgent`, `VerifyOriginalTests`, `ApproveAndMerge`, `DiscardWorktree`)
is evaluated against explicit preconditions outside the model.
"""

from __future__ import annotations

from dataclasses import dataclass, field
from typing import Any

from hermes.policy.engine import AGENT_ACTORS


@dataclass(frozen=True)
class ActionTypeSpec:
    name: str
    risk_tier: str  # LOW | MEDIUM | HIGH
    requires_human_approval: bool
    description: str


ACTION_REGISTRY: dict[str, ActionTypeSpec] = {
    "CreateWorktree": ActionTypeSpec(
        name="CreateWorktree",
        risk_tier="LOW",
        requires_human_approval=False,
        description="Branch an isolated worktree copy from base HEAD.",
    ),
    "RunConfinedAgent": ActionTypeSpec(
        name="RunConfinedAgent",
        risk_tier="MEDIUM",
        requires_human_approval=False,
        description="Execute a coding agent inside the OS-confined worktree with stripped API keys.",
    ),
    "VerifyOriginalTests": ActionTypeSpec(
        name="VerifyOriginalTests",
        risk_tier="LOW",
        requires_human_approval=False,
        description="Run checks, restore original unmodified tests if touched, and run offline secret scan.",
    ),
    "ApproveAndMerge": ActionTypeSpec(
        name="ApproveAndMerge",
        risk_tier="HIGH",
        requires_human_approval=True,
        description="Merge a verified worktree into base branch after explicit human approval.",
    ),
    "DiscardWorktree": ActionTypeSpec(
        name="DiscardWorktree",
        risk_tier="MEDIUM",
        requires_human_approval=False,
        description="Delete an isolated worktree and its temporary branch without touching base.",
    ),
}


@dataclass(frozen=True)
class ActionProposal:
    action_type: str
    actor: str
    target_id: str
    params: dict[str, Any] = field(default_factory=dict)


@dataclass(frozen=True)
class ActionDecision:
    action_type: str
    allowed: bool
    risk_tier: str
    requires_human_approval: bool
    reason: str
    failed_preconditions: tuple[str, ...] = ()


def evaluate_action(proposal: ActionProposal) -> ActionDecision:
    """Deterministically evaluate a governed Action Type proposal outside the model."""
    spec = ACTION_REGISTRY.get(proposal.action_type)
    if spec is None:
        return ActionDecision(
            action_type=proposal.action_type,
            allowed=False,
            risk_tier="HIGH",
            requires_human_approval=True,
            reason=f"unknown action type '{proposal.action_type}' (fail-closed)",
            failed_preconditions=("unknown_action_type",),
        )

    actor = (proposal.actor or "").strip().lower()
    if not actor or not proposal.target_id.strip():
        return ActionDecision(
            action_type=spec.name,
            allowed=False,
            risk_tier=spec.risk_tier,
            requires_human_approval=spec.requires_human_approval,
            reason="actor and target_id are required",
            failed_preconditions=("missing_actor_or_target",),
        )

    failed: list[str] = []
    params = proposal.params or {}

    if spec.requires_human_approval:
        if actor in AGENT_ACTORS:
            failed.append("agent actors cannot authorize human-gated actions")
        if params.get("approved") is not True:
            failed.append("explicit human approval is required")

    if spec.name == "ApproveAndMerge":
        if params.get("verdict_status") != "verified":
            failed.append("verification verdict must be 'verified' before merge")
        if int(params.get("secret_findings", 0)) > 0:
            failed.append("pre-merge secret scan must report 0 findings")

    if failed:
        return ActionDecision(
            action_type=spec.name,
            allowed=False,
            risk_tier=spec.risk_tier,
            requires_human_approval=spec.requires_human_approval,
            reason="; ".join(failed),
            failed_preconditions=tuple(failed),
        )

    return ActionDecision(
        action_type=spec.name,
        allowed=True,
        risk_tier=spec.risk_tier,
        requires_human_approval=spec.requires_human_approval,
        reason="all governed action preconditions satisfied",
        failed_preconditions=(),
    )
