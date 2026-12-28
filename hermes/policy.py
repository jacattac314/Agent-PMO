"""Deterministic policy gate outside the model (shared by hub and workers, ADR 0004)."""

from __future__ import annotations

import datetime as dt
import os
from dataclasses import dataclass, field
from enum import Enum
from pathlib import Path
from typing import Any, Callable


class State(str, Enum):
    QUEUED = "queued"
    APPROVAL = "approval_required"
    READY = "ready"
    RUNNING = "running"
    INTERRUPTED = "interrupted"
    FAILED = "failed"
    UNVERIFIED = "unverified"  # the agent finished, but no check has confirmed the result
    VERIFIED = "verified"
    DENIED = "denied"
    EXPIRED = "expired"


class Decision(str, Enum):
    ALLOW = "allow"
    REQUIRE_APPROVAL = "require_approval"
    DENY = "deny"


LOW_RISK_ACTIONS = frozenset(
    {
        "chat_read",
        "health_check",
        "run_tests",
        "pr_status_read",
        "search",
        "git_status",
        "lint_check",
        "read_audit",
        # Edits confined to an isolated worktree. Merge, push and everything outside it stay sensitive.
        "isolated_delivery",
    }
)

SENSITIVE_ACTIONS = frozenset(
    {
        "worktree_merge",
        "git_push",
        "file_write",
        "command_exec",
        "remote_dispatch_write",
        "deploy",
        "notify_external",
        "checklist_run_write",
        "aeil_apply",
        "chat_execute",
    }
)

AGENT_ALIASES: dict[str, str] = {
    "chatgpt": "codex",
    "gpt": "codex",
    "openai": "codex",
    "agy": "gemini",
    "ag": "antigravity",
    "google": "gemini",
    "anthropic": "claude",
    "xai": "grok",
    "meta": "muse",
    "ollama": "local",
    "lmstudio": "local",
    "oh": "openhands",
    "openhands-sdk": "openhands",
}

AGENT_FAMILY_MAP: dict[str, str] = {
    "gpt": "openai",
    "chatgpt": "openai",
    "o1": "openai",
    "o3": "openai",
    "o4": "openai",
    "codex": "openai",
    "openai": "openai",
    "gemini": "google",
    "agy": "google",
    "ag": "google",
    "antigravity": "google",
    "google": "google",
    "claude": "anthropic",
    "anthropic": "anthropic",
    "openhands": "openhands",
    "oh": "openhands",
    "openhands-sdk": "openhands",
    "grok": "xai",
    "xai": "xai",
    "muse": "meta",
    "meta": "meta",
    "local": "local",
    "ollama": "local",
    "lmstudio": "local",
}

AGENT_ACTORS = frozenset(
    set(AGENT_FAMILY_MAP.keys()) | {"hermes", "model", "agent", "assistant", "system", "bot"}
)


def normalize_agent_family(agent: str) -> str:
    """Normalize agent names, aliases, and versioned model IDs (e.g. gpt-5, claude-3-7-sonnet) to a canonical family."""
    low = (agent or "").strip().lower().lstrip("@")
    if not low:
        return ""
    if low in AGENT_FAMILY_MAP:
        return AGENT_FAMILY_MAP[low]
    for prefix, family in (
        ("gpt-", "openai"),
        ("o1-", "openai"),
        ("o3-", "openai"),
        ("o4-", "openai"),
        ("codex-", "openai"),
        ("openai/", "openai"),
        ("claude-", "anthropic"),
        ("anthropic/", "anthropic"),
        ("gemini-", "google"),
        ("gemini/", "google"),
        ("google/", "google"),
        ("antigravity-", "google"),
        ("antigravity/", "google"),
        ("openhands-", "openhands"),
        ("openhands/", "openhands"),
        ("grok-", "xai"),
        ("xai/", "xai"),
    ):
        if low.startswith(prefix):
            return family
    return low


def is_agent_actor(actor: str) -> bool:
    """Return True when actor matches any known agent, alias, orchestrator name, or model-version prefix."""
    low = (actor or "").strip().lower().lstrip("@")
    if not low:
        return False
    if low in AGENT_ACTORS:
        return True
    fam = normalize_agent_family(low)
    return fam in AGENT_ACTORS or fam in set(AGENT_FAMILY_MAP.values())


@dataclass(frozen=True)
class PolicyRequest:
    action: str
    project: str
    device: str
    project_path: str | None = None
    actor: str = "operator"
    metadata: dict[str, Any] = field(default_factory=dict)


@dataclass(frozen=True)
class PolicyResult:
    decision: Decision
    rule_id: str
    reason: str
    sensitive: bool = True

    @property
    def allowed_without_approval(self) -> bool:
        return self.decision == Decision.ALLOW


def validate_project_path(
    project_path: str | Path,
    allowed_roots: list[str | Path],
) -> tuple[bool, Path | None, str]:
    """Ensure a project path is inside ALLOWED_PROJECT_ROOTS with no traversal escape."""
    raw = str(project_path or "").strip()
    if not raw:
        return False, None, "empty project path"
    # Explicitly reject traversal tokens before resolution as defense-in-depth.
    parts = Path(raw).parts
    if ".." in parts:
        return False, None, "path traversal segment rejected"
    if not allowed_roots:
        return False, None, "no allowed project roots configured"
    try:
        expanded = os.path.expanduser(raw)
        resolved = Path(expanded).resolve(strict=False)
        real_resolved = Path(os.path.realpath(expanded))
        for root in allowed_roots:
            root_expanded = os.path.expanduser(str(root))
            root_resolved = Path(root_expanded).resolve(strict=False)
            root_real = Path(os.path.realpath(root_expanded))
            try:
                resolved.relative_to(root_resolved)
                real_resolved.relative_to(root_real)
                return True, real_resolved, "ok"
            except ValueError:
                continue
        return False, None, "project path outside ALLOWED_PROJECT_ROOTS"
    except Exception as exc:
        return False, None, f"path validation error: {type(exc).__name__}"


def resolve_project_by_name(
    project_name: str,
    allowed_roots: list[str | Path],
) -> tuple[bool, Path | None, str]:
    """Resolve a project directory by simple name under ALLOWED_PROJECT_ROOTS."""
    name = (project_name or "").strip()
    if not name or "/" in name or "\\" in name or ".." in name or name in (".", ".."):
        return False, None, "invalid project name"
    for root in allowed_roots:
        root_resolved = Path(os.path.expanduser(str(root))).resolve(strict=False)
        candidate = (root_resolved / name).resolve(strict=False)
        try:
            candidate.relative_to(root_resolved)
        except ValueError:
            continue
        if candidate.exists() and candidate.is_dir():
            return True, candidate, "ok"
    return False, None, f"project '{name}' not found under allowed roots"


class PolicyEngine:
    """Shared deterministic policy gate evaluated identically on hub and workers."""

    def __init__(
        self,
        *,
        allowed_roots: list[str | Path] | None = None,
        authorized_devices: set[str] | None = None,
        device_projects: dict[str, set[str]] | None = None,
        external_evaluator: Callable[[PolicyRequest], Decision | None] | None = None,
    ) -> None:
        self.allowed_roots = [Path(r) for r in (allowed_roots or [])]
        self.authorized_devices = set(authorized_devices) if authorized_devices is not None else None
        self.device_projects = {k: set(v) for k, v in (device_projects or {}).items()}
        self.external_evaluator = external_evaluator

    def evaluate(self, req: PolicyRequest) -> PolicyResult:
        """Fail-closed policy check outside the model."""
        try:
            if not req.action or not req.project or not req.device:
                return PolicyResult(Decision.DENY, "missing_scope", "action, project, and device are required", True)

            if ".." in req.project or "/" in req.project or "\\" in req.project:
                return PolicyResult(Decision.DENY, "invalid_project", "project name contains forbidden path characters", True)

            if req.project_path is not None and self.allowed_roots:
                ok, _, reason = validate_project_path(req.project_path, self.allowed_roots)
                if not ok:
                    return PolicyResult(Decision.DENY, "sandbox_root_violation", reason, True)

            if self.authorized_devices is not None and req.device not in self.authorized_devices:
                return PolicyResult(Decision.DENY, "unauthorized_device", f"device '{req.device}' is not authorized", True)

            if req.device in self.device_projects and self.device_projects[req.device]:
                if req.project not in self.device_projects[req.device]:
                    return PolicyResult(
                        Decision.DENY,
                        "project_device_mismatch",
                        f"project '{req.project}' is not authorized on device '{req.device}'",
                        True,
                    )

            # Optional OPA / external deterministic policy hook (always fail-closed on exception).
            if self.external_evaluator is not None:
                ext_decision = self.external_evaluator(req)
                if ext_decision == Decision.DENY:
                    return PolicyResult(Decision.DENY, "external_policy_deny", "denied by external policy engine", True)
                if ext_decision == Decision.REQUIRE_APPROVAL:
                    return PolicyResult(
                        Decision.REQUIRE_APPROVAL,
                        "external_policy_approval",
                        "approval required by external policy engine",
                        True,
                    )

            if req.action in LOW_RISK_ACTIONS:
                return PolicyResult(Decision.ALLOW, "low_risk_allowlist", f"low-risk action '{req.action}' allowed", False)

            if req.action in SENSITIVE_ACTIONS:
                return PolicyResult(
                    Decision.REQUIRE_APPROVAL,
                    "sensitive_action_gate",
                    f"sensitive action '{req.action}' requires operator approval",
                    True,
                )

            return PolicyResult(
                Decision.DENY,
                "unsupported_action",
                f"unsupported action '{req.action}' denied by default (fail-closed)",
                True,
            )
        except Exception as exc:
            # ADR 0004: Policy errors always count as denied.
            return PolicyResult(Decision.DENY, "policy_error_fail_closed", f"policy evaluation error: {type(exc).__name__}", True)

    @staticmethod
    def validate_approval(
        approval: dict[str, Any] | None,
        *,
        job: dict[str, Any],
        now: dt.datetime | None = None,
    ) -> tuple[bool, str]:
        """Revalidate an operator approval strictly bound to exact job, action, project, device, payload, and expiry."""
        if not approval:
            return False, "missing approval"
        actor = str(approval.get("actor", "")).strip().lower()
        if not actor or is_agent_actor(actor):
            return False, "model/agent actor cannot authorize approval"
        decision = approval.get("decision")
        if decision != "approved":
            return False, f"approval status is '{decision}', not 'approved'"
        if approval.get("job_id") != job.get("job_id"):
            return False, "approval job_id mismatch"
        if approval.get("action") != job.get("action"):
            return False, "approval action mismatch"
        if approval.get("project") != job.get("project"):
            return False, "approval project mismatch"
        if approval.get("device") != job.get("node_id"):
            return False, "approval device mismatch"
        if approval.get("payload_hash") != job.get("payload_hash"):
            return False, "approval payload_hash mismatch"
        expires_raw = approval.get("expires_at", "")
        try:
            expires_dt = dt.datetime.strptime(expires_raw, "%Y-%m-%dT%H:%M:%SZ").replace(tzinfo=dt.timezone.utc)
        except Exception:
            return False, "invalid approval expiry timestamp"
        now_dt = now or dt.datetime.now(dt.timezone.utc)
        if now_dt > expires_dt:
            return False, "approval expired"
        return True, "ok"


@dataclass
class Job:
    """In-memory reference state machine (superset of PR #1 hermes_policy.Job) with expiry & revalidation."""

    project: str
    device: str
    sensitive: bool = True
    state: State = State.QUEUED
    approved_by: str = ""
    approval_expires_at: dt.datetime | None = None

    def route(self, *, online: bool, allowed: bool) -> None:
        if self.state != State.QUEUED:
            raise ValueError("Job already routed")
        if not allowed:
            self.state = State.FAILED
        elif online:
            self.state = State.APPROVAL if self.sensitive else State.READY

    def approve(
        self,
        *,
        actor: str = "operator",
        expires_at: dt.datetime | None = None,
        now: dt.datetime | None = None,
    ) -> None:
        if self.state != State.APPROVAL:
            raise ValueError("No pending approval")
        if not actor or not actor.strip() or is_agent_actor(actor):
            raise ValueError("Model reply cannot authorize approval")
        now_dt = now or dt.datetime.now(dt.timezone.utc)
        if expires_at is not None and now_dt > expires_at:
            self.state = State.EXPIRED
            raise ValueError("Approval expired")
        self.approved_by = actor
        self.approval_expires_at = expires_at
        self.state = State.READY

    def deny(self) -> None:
        if self.state != State.APPROVAL:
            raise ValueError("No pending approval")
        self.state = State.DENIED

    def start(self, *, online: bool, allowed: bool, now: dt.datetime | None = None) -> None:
        now_dt = now or dt.datetime.now(dt.timezone.utc)
        if self.approval_expires_at is not None and now_dt > self.approval_expires_at:
            self.state = State.EXPIRED
            raise ValueError("Dispatch blocked: approval expired")
        if self.state != State.READY or not online or not allowed:
            raise ValueError("Dispatch blocked")
        self.state = State.RUNNING

    def finish(self, *, exit_code: int, evidence: str, checks_passed: bool) -> None:
        if self.state != State.RUNNING:
            raise ValueError("Job not running")
        self.state = (
            State.VERIFIED
            if exit_code == 0 and evidence.strip() and checks_passed
            else State.FAILED
        )
