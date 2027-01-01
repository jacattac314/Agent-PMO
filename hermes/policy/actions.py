"""Palantir-style Governed Action Types with deterministic risk tiers and fail-closed preconditions.

Agents never mutate repository state directly: every transition (`CreateWorktree`,
`RunConfinedAgent`, `VerifyOriginalTests`, `ApproveAndMerge`, `DiscardWorktree`)
is evaluated against explicit preconditions outside the model.
"""

from __future__ import annotations

import re
from dataclasses import dataclass, field
from typing import Any

from hermes.policy.engine import AGENT_ACTORS

_NON_HUMAN_TOKENS = frozenset(
    {
        "agent",
        "bot",
        "claude",
        "codex",
        "gemini",
        "antigravity",
        "policy",
        "system",
        "worker",
        "automation",
        "ci",
        "runner",
    }
)


def is_agent_or_automation_actor(actor: str) -> bool:
    """Return True if `actor` matches any known agent or automation identity (token/prefix-aware)."""
    norm = (actor or "").strip().lower()
    if not norm:
        return True
    if norm in AGENT_ACTORS or norm in _NON_HUMAN_TOKENS:
        return True
    parts = [p for p in re.split(r"[^a-z0-9]+", norm) if p]
    return any(p in AGENT_ACTORS or p in _NON_HUMAN_TOKENS for p in parts)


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
        description="Run checks in a fresh checkout, restore original unmodified tests if touched, and run offline secret scan.",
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
    """Deterministically evaluate a governed Action Type proposal outside the model (fail-closed)."""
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
    if not actor or not (proposal.target_id or "").strip():
        return ActionDecision(
            action_type=spec.name,
            allowed=False,
            risk_tier=spec.risk_tier,
            requires_human_approval=spec.requires_human_approval,
            reason="actor and target_id are required",
            failed_preconditions=("missing_actor_or_target",),
        )

    failed: list[str] = []
    params = proposal.params if isinstance(proposal.params, dict) else {}

    if spec.requires_human_approval:
        if is_agent_or_automation_actor(actor):
            failed.append("agent actors cannot authorize human-gated actions")
        if params.get("approved") is not True:
            failed.append("explicit human approval is required")

    if spec.name == "ApproveAndMerge":
        if params.get("verdict_status") != "verified":
            failed.append("verification verdict must be 'verified' before merge")
        raw_sf = params.get("secret_findings", None)
        if not isinstance(raw_sf, int) or isinstance(raw_sf, bool) or raw_sf != 0:
            failed.append("pre-merge secret scan must report explicit integer 0 findings")

    if spec.name == "DiscardWorktree" and is_agent_or_automation_actor(actor):
        failed.append("agent actors cannot discard worktrees")

    if spec.name == "RunConfinedAgent":
        sb_mode = str(params.get("sandbox_mode", "best_effort") or "best_effort").strip().lower()
        if sb_mode not in ("best_effort", "strict"):
            failed.append("RunConfinedAgent requires sandbox_mode 'best_effort' or 'strict'")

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
