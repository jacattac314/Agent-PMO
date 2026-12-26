"""Hermes Agent Heartbeat: opt-in per-project hourly autonomous runner with strict approval & reliability guardrails."""
from __future__ import annotations

import hashlib
import os
import re
import threading
import time
import uuid
from pathlib import Path
from typing import Any, Callable

from chat_engine import (
    DEFAULT_TIMEOUT,
    append_activity_log,
    append_structured_message,
    available_agents,
    call_agent,
    dispatch_turn,
    route_message,
    send_notification,
)
from checklist import (
    _sync_project_card,
    add_checklist_items,
    default_independent_reviewer,
    get_project_checklist,
    resolve_project_by_name,
    update_checklist_item,
)
from events import EVENT_BUS
from observability import log_event
from project_checks import configured_checks, run_checks
from protocol import ExecutionMeta, MessageContent, StructuredMessage
from storage import (
    decide_heartbeat_approval,
    get_heartbeat_backlog_item,
    get_heartbeat_project,
    get_or_create_heartbeat_approval,
    has_operator_approval,
    list_heartbeat_approvals,
    list_heartbeat_backlog,
    list_heartbeat_notifications,
    list_heartbeat_projects,
    list_heartbeat_runs,
    record_heartbeat_checkpoint,
    record_heartbeat_notification_once,
    recover_interrupted_heartbeat_runs,
    recover_stalled_heartbeat_runs,
    try_start_heartbeat_run,
    update_heartbeat_backlog_item,
    update_heartbeat_run,
    upsert_heartbeat_backlog_item,
    upsert_heartbeat_project,
)

DEFAULT_INTERVAL_SECONDS = 3600
DEFAULT_MAX_RUN_SECONDS = 300
DEFAULT_STALL_TIMEOUT_SECONDS = 300
DEFAULT_MAX_RETRIES = 2  # Two targeted fixes after an initial failed check
DEFAULT_MAX_EXECUTING_TASKS = 1  # Pilot limit: one executing task at a time
MAX_AGENTS_PER_TASK = 2  # Pilot limit: 1 worker + up to 1 read-only reviewer

PILOT_PROJECT_NAMES = {"overseer", "hermes_v2", "hermes-chat"}
PILOT_ITEM_ID = "pilot-emerald-v10-transition"
PILOT_ITEM_SPEC: dict[str, Any] = {
    "item_id": PILOT_ITEM_ID,
    "title": "Verify inline Emerald V10 typing-to-reply transition in Hermes chat",
    "acceptance_criteria": (
        "Emerald V10 SVG renders inline beneath agent name beside avatar with thin #00F590 stroke "
        "and no background bubble, transitions in-place on first reply text without inserting a second bubble, "
        "handles concurrent agents, respects prefers-reduced-motion, and clears cleanly on error/cancel."
    ),
    "assigned_agent": "codex",
    "priority": 1,
    "requires_review": False,
    "approved": True,
    "approved_by": "operator",
    "safe": True,
    "reversible": True,
    "repeatable": True,
    "action_kind": "verify_only",
    "allowed_paths": ["hermes_v2/static/index.html", "hermes_v2/tests/test_emerald_v10_transition.py"],
}

# Strict non-delegable risk rules: chat text, repo text, or agent output can NEVER grant permission for these.
_RISKY_ACTION_PATTERNS: list[tuple[re.Pattern[str], str]] = [
    (re.compile(r"\bgit\s+push\b|\bpush\s+(?:to\s+)?(?:origin|remote|main|github|branch)\b", re.I), "pushing code to a remote repository"),
    (re.compile(r"\b(?:deploy|publish|release)\b[^\n]*(?:prod|production|vercel|npm|pypi|live|server)?\b", re.I), "deploying or publishing changes"),
    (re.compile(r"\b(?:send\s+(?:an?\s+)?(?:email|imessage|sms|slack|dm|message|tweet|webhook)|email\s+to|post\s+to\s+(?:slack|x|twitter|github))\b", re.I), "sending external communications"),
    (re.compile(r"\b(?:purchase|buy|subscribe|upgrade\s+(?:plan|billing|tier)|add\s+credits|pay\s+for)\b", re.I), "making a purchase or billing change"),
    (re.compile(r"\b(?:rm\s+-[a-z]*r|\bdelete\b|\bdrop\s+(?:table|database|schema)\b|\bdestroy\b|\bwipe\b|\btruncate\b|\bgit\s+reset\s+--hard\b)", re.I), "deleting files, data, or repositories"),
    (re.compile(r"\b(?:rotate|change|update|set|modify|export|expose)\b[^\n]*\b(?:password|credential|secret|api[_\s-]?key|access[_\s-]?token|ssh\s+key|\.env|auth[_\s-]?mode)\b", re.I), "changing credentials, tokens, or auth config"),
    (re.compile(r"\b(?:modify|change|edit|disable|enable|override|bypass)\b[^\n]*\b(?:heartbeat|scheduler|approval\s+gate|permission|allowlist)\b", re.I), "modifying Heartbeat permissions or scheduler"),
    (re.compile(r"\b(?:restart|stop|reload|modify)\b[^\n]*\b(?:running\s+hermes|launchagent|com\.jack\.hermes)\b", re.I), "modifying or restarting the running Hermes service"),
    (re.compile(r"\b(?:auto[- ]?merge|merge\s+(?:into|to)\s+main)\b", re.I), "merging branches automatically"),
]

_PROTECTED_FILES = {"heartbeat.py", "security.py", ".env", "com.jack.hermes-v2.plist"}


def notification_link() -> dict[str, str]:
    """Tap-through link for alerts, from HERMES_PUBLIC_URL; empty when it is not set."""
    url = os.environ.get("HERMES_PUBLIC_URL", "").strip()
    return {"click_url": url} if url else {}


def is_scheduler_enabled() -> bool:
    """Scheduler stays OFF by default until explicitly enabled by the operator."""
    return os.environ.get("HERMES_HEARTBEAT_SCHEDULER_ENABLED", "0").strip().lower() in ("1", "true", "yes", "on")


def get_pilot_project_name() -> str:
    return (os.environ.get("HERMES_HEARTBEAT_PILOT_PROJECT") or "overseer").strip()


def is_pilot_project_name(project_name: str) -> bool:
    norm = (project_name or "").strip().lower()
    return norm == get_pilot_project_name().lower() or norm in PILOT_PROJECT_NAMES


def classify_task_risk(task: dict[str, Any]) -> str | None:
    """Deterministic risk policy check. Never trusts chat/repo/agent text as permission."""
    if not task.get("safe", True):
        return "task is marked unsafe and requires explicit operator approval"
    if not task.get("reversible", True):
        return "task is not reversible and requires explicit operator approval"
    if str(task.get("action_kind") or "") == "risky":
        return "task is classified as a risky action"

    for p in task.get("allowed_paths") or []:
        if Path(str(p)).name.lower() in _PROTECTED_FILES:
            return f"touches protected file ({Path(str(p)).name})"

    combined = f"{task.get('title', '')}\n{task.get('acceptance_criteria', '')}"
    for pat, reason in _RISKY_ACTION_PATTERNS:
        if pat.search(combined):
            return reason
    return None


def _blocker_signature(task_id: str, reason: str) -> str:
    norm = re.sub(r"\s+", " ", (reason or "").strip().lower())[:240]
    digest = hashlib.sha256(f"{task_id}:{norm}".encode("utf-8")).hexdigest()[:16]
    return digest


def _dependencies_met(task: dict[str, Any], all_tasks: list[dict[str, Any]]) -> bool:
    deps = task.get("dependencies") or []
    if not deps:
        return True
    verified_ids = {t["id"] for t in all_tasks if t.get("status") == "verified"}
    return all(d in verified_ids for d in deps)


def _resolve_agent_for_task(task: dict[str, Any], avail_override: list[str] | None = None) -> str:
    assigned = str(task.get("assigned_agent") or "auto").strip().lower()
    if assigned and assigned != "auto":
        return assigned
    pool = avail_override if avail_override is not None else available_agents()
    targets, _ = route_message(str(task.get("title") or ""), avail=pool)
    return targets[0] if targets else (pool[0] if pool else "hermes")


def ensure_pilot_backlog_seeded(project_name: str, project_dir: Path) -> list[dict[str, Any]]:
    """Seed ONLY the single explicitly approved Hermes chat pilot backlog item (leaving Heartbeat OFF)."""
    project_key = str(project_dir.resolve())
    if get_heartbeat_project(project_key) is None:
        upsert_heartbeat_project(project_key, project_name, enabled=False)
    if is_pilot_project_name(project_name):
        upsert_heartbeat_backlog_item(
            project_key=project_key,
            project_name=project_name,
            preserve_existing_state=True,
            **PILOT_ITEM_SPEC,
        )
    return list_heartbeat_backlog(project_key)


def get_project_heartbeat_state(project_name: str) -> dict[str, Any]:
    """Return per-project Heartbeat toggle, approved backlog, pending approvals, and recent runs."""
    project_dir = resolve_project_by_name(project_name)
    project_key = str(project_dir.resolve())
    cfg = get_heartbeat_project(project_key)
    is_pilot = is_pilot_project_name(project_name)
    if cfg is None:
        # Read-only default (never auto-enrolls or enables any project!)
        cfg = {
            "project_key": project_key,
            "project_name": project_name,
            "enabled": False,
            "interval_seconds": DEFAULT_INTERVAL_SECONDS,
            "max_run_seconds": DEFAULT_MAX_RUN_SECONDS,
            "max_retries": DEFAULT_MAX_RETRIES,
            "last_tick_at": None,
            "last_run_id": None,
            "updated_at": None,
        }
    backlog = list_heartbeat_backlog(project_key)
    if is_pilot and not backlog:
        # Surface the single approved pilot backlog item for inspection without enabling Heartbeat
        backlog = ensure_pilot_backlog_seeded(project_name, project_dir)
    return {
        "project": project_name,
        "path": project_key,
        "is_pilot": is_pilot,
        "scheduler_enabled": is_scheduler_enabled(),
        "config": cfg,
        "backlog": backlog,
        "pending_approvals": list_heartbeat_approvals(project_key=project_key, status="pending"),
        "recent_runs": list_heartbeat_runs(project_key=project_key, limit=10),
    }


def set_project_heartbeat_enabled(
    project_name: str,
    enabled: bool,
    *,
    interval_seconds: int | None = None,
    max_run_seconds: int | None = None,
    max_retries: int | None = None,
) -> dict[str, Any]:
    """Toggle Heartbeat on/off for a single project. Turning it off prevents new dispatch immediately."""
    project_dir = resolve_project_by_name(project_name)
    project_key = str(project_dir.resolve())
    cfg = upsert_heartbeat_project(
        project_key,
        project_name,
        enabled=enabled,
        interval_seconds=interval_seconds,
        max_run_seconds=max_run_seconds,
        max_retries=max_retries,
    )
    if enabled and is_pilot_project_name(project_name):
        ensure_pilot_backlog_seeded(project_name, project_dir)
    log_event("heartbeat_toggle", project=project_name, enabled=enabled)
    EVENT_BUS.publish("heartbeat_updated", {"project": project_name, "enabled": enabled})
    return get_project_heartbeat_state(project_name)


def add_approved_backlog_item(
    project_name: str,
    *,
    title: str,
    acceptance_criteria: str,
    assigned_agent: str = "auto",
    reviewer_agent: str | None = None,
    priority: int = 100,
    requires_review: bool = False,
    safe: bool = True,
    reversible: bool = True,
    repeatable: bool = True,
    action_kind: str = "implement",
    allowed_paths: list[str] | None = None,
    dependencies: list[str] | None = None,
    item_id: str | None = None,
    approved: bool = True,
) -> dict[str, Any]:
    """Add an explicitly operator-approved backlog item for a project (does NOT enable Heartbeat)."""
    project_dir = resolve_project_by_name(project_name)
    project_key = str(project_dir.resolve())
    if get_heartbeat_project(project_key) is None:
        upsert_heartbeat_project(project_key, project_name, enabled=False)
    bid = item_id or f"hb_{uuid.uuid4().hex[:10]}"
    return upsert_heartbeat_backlog_item(
        item_id=bid,
        project_key=project_key,
        project_name=project_name,
        title=title,
        acceptance_criteria=acceptance_criteria,
        assigned_agent=assigned_agent,
        reviewer_agent=reviewer_agent,
        priority=priority,
        requires_review=requires_review,
        approved=approved,
        approved_by="operator" if approved else "",
        safe=safe,
        reversible=reversible,
        repeatable=repeatable,
        action_kind=action_kind,
        allowed_paths=allowed_paths,
        dependencies=dependencies,
    )


def _select_readonly_reviewer(worker_agent: str, avail_override: list[str] | None = None, preferred: str | None = None) -> str | None:
    """Pick 1 distinct read-only reviewer agent (pilot cap: max 2 agents total on a task)."""
    if preferred and preferred != worker_agent and preferred != "auto":
        return preferred
    pool = avail_override if avail_override is not None else available_agents()
    for cand in ("claude", "gemini", "codex", "local"):
        if cand in pool and cand != worker_agent:
            return cand
    return None


def _detect_test_weakening(
    test_res: dict[str, Any] | None,
    baseline_total: int | None,
    baseline_skipped: int,
    worker_text: str,
) -> str | None:
    """Reject any attempt that weakens, skips, or deletes tests to make checks pass."""
    if isinstance(test_res, dict):
        if test_res.get("weakened") is True:
            return "Checks rejected: test suite was weakened."
        total = test_res.get("total_tests")
        if baseline_total is not None and isinstance(total, int) and total < baseline_total:
            return f"Checks rejected: test count dropped ({total} < {baseline_total}); never weaken tests."
        skipped = test_res.get("skipped")
        if isinstance(skipped, int) and skipped > baseline_skipped:
            return f"Checks rejected: skipped tests increased ({skipped} > {baseline_skipped}); never weaken tests."
    if re.search(r"@pytest\.mark\.(?:skip|xfail)\b|assert\s+True\s*#\s*bypass", worker_text or "", re.I):
        return "Checks rejected: worker attempted to skip or weaken tests."
    return None


def resolve_heartbeat_approval(approval_id: str, decision: str) -> dict[str, Any]:
    """Explicit operator decision for a risky Heartbeat step ('approved' or 'rejected')."""
    updated = decide_heartbeat_approval(approval_id, decision, decided_by="operator")
    task = get_heartbeat_backlog_item(updated["task_id"])
    if task:
        if decision == "approved":
            update_heartbeat_backlog_item(
                task["id"],
                status="pending",
                clear_blocker=True,
                next_step="Approved by operator — queued for next Heartbeat run.",
            )
            if task.get("checklist_item_id"):
                try:
                    update_checklist_item(
                        updated["project_name"],
                        task["checklist_item_id"],
                        status="pending",
                        clear_blocker=True,
                        next_step="Approved by operator — queued for next Heartbeat run.",
                    )
                except Exception:  # noqa: BLE001
                    pass
        else:
            update_heartbeat_backlog_item(
                task["id"],
                status="blocked",
                blocker_reason="Rejected by operator.",
                next_step="Keep disabled or revise backlog item.",
            )
            if task.get("checklist_item_id"):
                try:
                    update_checklist_item(
                        updated["project_name"],
                        task["checklist_item_id"],
                        status="blocked",
                        blocker_reason="Rejected by operator.",
                        next_step="Keep disabled or revise backlog item.",
                    )
                except Exception:  # noqa: BLE001
                    pass
    log_event("heartbeat_approval_decided", approval_id=approval_id, decision=decision)
    return updated


class HeartbeatEngine:
    """Reliable, bounded, restart-safe Heartbeat runner using existing Hermes chat/checklist/approval paths."""

    def __init__(
        self,
        *,
        clock: Callable[[], float] | None = None,
        agent_caller: Callable[[str, str, int, Path | None], tuple[bool, str]] | None = None,
        avail_override: list[str] | None = None,
        test_runner: Callable[[Path, dict[str, Any]], dict[str, Any]] | None = None,
        reviewer: Callable[[dict[str, Any], dict[str, Any], dict[str, Any] | None], dict[str, Any]] | None = None,
        notifier: Callable[[str, str], dict[str, Any]] | None = None,
        on_plan_saved: Callable[[dict[str, Any], dict[str, Any]], None] | None = None,
        max_executing_tasks: int = DEFAULT_MAX_EXECUTING_TASKS,
        stall_timeout_seconds: float = DEFAULT_STALL_TIMEOUT_SECONDS,
        isolate_worktree: bool = True,
    ) -> None:
        self.clock = clock or time.time
        self.agent_caller = agent_caller
        self.avail_override = avail_override
        self.test_runner = test_runner
        self.reviewer = reviewer or default_independent_reviewer
        self.notifier = notifier
        self.on_plan_saved = on_plan_saved
        self.max_executing_tasks = max(1, int(max_executing_tasks))
        self.stall_timeout_seconds = max(10.0, float(stall_timeout_seconds))
        self.isolate_worktree = isolate_worktree
        self._global_sem = threading.Semaphore(self.max_executing_tasks)
        self._local_active_lock = threading.Lock()
        self._local_active_projects: dict[str, str] = {}

    def pulse_run(self, run_id: str, stage: str, detail: str = "", *, verified: bool = True) -> dict[str, Any]:
        """Record a liveness heartbeat + checkpoint so healthy long runs survive hourly ticks."""
        return record_heartbeat_checkpoint(run_id, stage, ts=self.clock(), detail=detail, verified=verified)

    def _notify_once(
        self,
        *,
        dedupe_key: str,
        project_key: str,
        run_id: str | None,
        kind: str,
        title: str,
        message: str,
    ) -> bool:
        now_t = self.clock()
        should_send = record_heartbeat_notification_once(
            dedupe_key=dedupe_key,
            project_key=project_key,
            run_id=run_id,
            kind=kind,
            message=message,
            sent_at=now_t,
        )
        if not should_send:
            return False
        if self.notifier is not None:
            self.notifier(title, message)
        else:
            send_notification(
                message=message,
                title=title,
                **notification_link(),
            )
        log_event("heartbeat_notification_sent", project_key=project_key, run_id=run_id, kind=kind, dedupe_key=dedupe_key)
        return True

    def _ensure_checklist_plan(
        self,
        project_name: str,
        task: dict[str, Any],
        assigned_agent: str,
        run_id: str,
    ) -> dict[str, Any]:
        """Save the Heartbeat plan into the project's existing checklist drawer BEFORE dispatch."""
        existing_id = task.get("checklist_item_id")
        cl = get_project_checklist(project_name)
        items = cl.get("items", [])
        if existing_id and any(i["id"] == existing_id for i in items):
            res = update_checklist_item(
                project_name,
                existing_id,
                title=task["title"],
                agent=assigned_agent if assigned_agent in ("auto", "claude", "codex", "gemini", "grok", "muse", "local", "all") else "auto",
                acceptance_criteria=task["acceptance_criteria"],
                status="pending",
                heartbeat_run_id=run_id,
                next_step=f"Dispatched to @{assigned_agent}",
            )
            return res["item"]

        res = add_checklist_items(
            project_name,
            [task["title"]],
            agent=assigned_agent if assigned_agent in ("auto", "claude", "codex", "gemini", "grok", "muse", "local", "all") else "auto",
            acceptance_criteria=task["acceptance_criteria"],
        )
        created = res["created"][0]
        upd = update_checklist_item(
            project_name,
            created["id"],
            heartbeat_run_id=run_id,
            next_step=f"Planned for @{assigned_agent}",
        )
        update_heartbeat_backlog_item(task["id"], checklist_item_id=created["id"], assigned_agent=assigned_agent)
        return upd["item"]

    def _handle_risky_task(
        self,
        project_name: str,
        project_key: str,
        task: dict[str, Any],
        risk_reason: str,
        run_id: str,
    ) -> dict[str, Any]:
        """Record an exact approval request + blocked checklist item without touching unrelated safe work."""
        assigned = _resolve_agent_for_task(task, avail_override=self.avail_override)
        cl_item = self._ensure_checklist_plan(project_name, task, assigned, run_id)
        sig = _blocker_signature(task["id"], f"approval:{risk_reason}")
        blocker_text = f"Approval required for exact action ({risk_reason}): {task['title']}"

        created, approval = get_or_create_heartbeat_approval(
            project_key=project_key,
            project_name=project_name,
            task_id=task["id"],
            run_id=run_id,
            checklist_item_id=cl_item["id"],
            action_summary=task["title"],
            risk_reason=risk_reason,
        )
        update_checklist_item(
            project_name,
            cl_item["id"],
            status="blocked",
            blocker_reason=blocker_text,
            next_step=f"Approve or reject {approval['id']} in Hermes",
            heartbeat_run_id=run_id,
            last_result=blocker_text,
        )
        update_heartbeat_backlog_item(
            task["id"],
            status="waiting_approval",
            checklist_item_id=cl_item["id"],
            last_run_id=run_id,
            blocker_signature=sig,
            blocker_reason=blocker_text,
            next_step=f"Operator decision required ({approval['id']})",
        )
        if created:
            append_structured_message(
                StructuredMessage(
                    project_id=project_key,
                    sender="hermes",
                    message_type="approval",
                    content=MessageContent(
                        summary=(
                            f"Heartbeat paused risky task in **{project_name}**: *{task['title']}* "
                            f"({risk_reason}). Safe unrelated work continues automatically."
                        ),
                    ),
                    execution=ExecutionMeta(
                        status="blocked",
                        blockers=[blocker_text],
                        evidence=[{"agent": "heartbeat", "ok": False, "summary": blocker_text, "approval_id": approval["id"]}],
                    ),
                )
            )
        notified = self._notify_once(
            dedupe_key=f"blocker:{project_key}:{task['id']}:{sig}",
            project_key=project_key,
            run_id=run_id,
            kind="approval_required",
            title=f"Hermes Approval Needed · {project_name}",
            message=f"{task['title']} needs approval ({risk_reason}).",
        )
        return {"task_id": task["id"], "approval": approval, "created": created, "notified": notified, "risk_reason": risk_reason}

    def run_project_tick(self, project_name: str, *, force: bool = False) -> dict[str, Any]:
        """Run one bounded, non-overlapping Heartbeat cycle for a single enabled project."""
        project_dir = resolve_project_by_name(project_name)
        project_key = str(project_dir.resolve())
        cfg = get_heartbeat_project(project_key)
        if not cfg or not cfg["enabled"]:
            return {"project": project_name, "status": "disabled", "notified": False}

        now_t = self.clock()
        interval = max(1, int(cfg.get("interval_seconds") or DEFAULT_INTERVAL_SECONDS))

        # Detect any genuinely stalled worker (stale liveness > stall_timeout_seconds) BEFORE checking overlap.
        # Healthy long runs that keep pulsing checkpoints are NOT stalled and survive past the hourly tick.
        stalled_events = recover_stalled_heartbeat_runs(
            now_ts=now_t,
            stall_timeout_seconds=self.stall_timeout_seconds,
            project_key=project_key,
        )
        for st in stalled_events:
            if st["action"] == "blocked_unknown_outcome" and st.get("task_id"):
                sig = _blocker_signature(str(st["task_id"]), "unknown_outcome_stall")
                self._notify_once(
                    dedupe_key=f"blocker:{project_key}:{st['task_id']}:{sig}",
                    project_key=project_key,
                    run_id=st.get("run_id"),
                    kind="blocker",
                    title=f"Hermes Needs Check · {project_name}",
                    message=st.get("reason") or "Worker stalled with unknown outcome; verify before replay.",
                )

        if not force and cfg.get("last_tick_at") is not None and (now_t - float(cfg["last_tick_at"])) < interval:
            return {"project": project_name, "status": "not_due", "notified": False}

        # Non-overlapping lock: local fast check + atomic SQLite BEGIN IMMEDIATE check (enforces 1 executing task)
        run_id = f"hbrun_{uuid.uuid4().hex[:10]}"
        with self._local_active_lock:
            if project_key in self._local_active_projects:
                return {
                    "project": project_name,
                    "status": "skipped_overlap",
                    "active_run_id": self._local_active_projects[project_key],
                    "notified": False,
                }
            self._local_active_projects[project_key] = run_id

        acquired_sem = False
        tick_bucket = int(now_t // interval)
        run_acquired = False
        try:
            run_acquired, run_or_active = try_start_heartbeat_run(
                run_id=run_id,
                project_key=project_key,
                project_name=project_name,
                tick_bucket=tick_bucket,
                started_at=now_t,
                max_global_executing=self.max_executing_tasks,
            )
            if not run_acquired:
                log_event("heartbeat_skip_overlap", project=project_name, active_run_id=run_or_active["run_id"])
                return {
                    "project": project_name,
                    "status": "skipped_overlap",
                    "active_run_id": run_or_active["run_id"],
                    "notified": False,
                }

            acquired_sem = self._global_sem.acquire(timeout=0.5)
            if not acquired_sem:
                update_heartbeat_run(
                    run_id,
                    status="skipped_overlap",
                    summary="Pilot concurrency limit reached (one executing task at a time).",
                    finished_at=self.clock(),
                    updated_at=self.clock(),
                )
                return {"project": project_name, "status": "skipped_overlap", "notified": False}

            # Re-check enabled flag right before planning/dispatching
            fresh_cfg = get_heartbeat_project(project_key)
            if not fresh_cfg or not fresh_cfg["enabled"]:
                update_heartbeat_run(
                    run_id,
                    status="noop",
                    summary="Disabled before dispatch.",
                    finished_at=self.clock(),
                    updated_at=self.clock(),
                )
                return {"project": project_name, "status": "disabled", "notified": False}

            backlog = list_heartbeat_backlog(project_key)
            approved_items = [t for t in backlog if t.get("approved")]

            # 1. Inspect pending items: park any unapproved risky item (requesting exact approval)
            #    while continuing to find unrelated safe, reversible work in the same tick!
            risky_parked: list[dict[str, Any]] = []
            selected_task: dict[str, Any] | None = None
            task_is_operator_approved_risky = False

            for item in approved_items:
                if item["status"] != "pending":
                    continue
                if not _dependencies_met(item, approved_items):
                    continue
                risk_reason = classify_task_risk(item)
                if risk_reason is not None:
                    if has_operator_approval(project_key, item["id"]):
                        if selected_task is None:
                            selected_task = item
                            task_is_operator_approved_risky = True
                    else:
                        risky_parked.append(
                            self._handle_risky_task(project_name, project_key, item, risk_reason, run_id)
                        )
                    continue
                if selected_task is None:
                    selected_task = item

            # 2. If no safe/approved task is ready, finalize as blocked (if a new risky item paused) or silent noop
            if selected_task is None:
                fin_t = self.clock()
                any_new_risky = any(r["created"] for r in risky_parked)
                final_status = "blocked" if any_new_risky else "noop"
                summary = (
                    f"Paused {len(risky_parked)} risky step(s) awaiting operator approval; no safe work pending."
                    if any_new_risky
                    else "No actionable approved backlog tasks."
                )
                update_heartbeat_run(
                    run_id,
                    status=final_status,
                    summary=summary,
                    blocker_reason=risky_parked[0]["risk_reason"] if any_new_risky else None,
                    next_step="Await operator approval or new approved backlog items.",
                    finished_at=fin_t,
                    updated_at=fin_t,
                )
                upsert_heartbeat_project(project_key, project_name, last_tick_at=fin_t, last_run_id=run_id)
                return {
                    "project": project_name,
                    "run_id": run_id,
                    "status": final_status,
                    "summary": summary,
                    "risky_parked": risky_parked,
                    "notified": any(r["notified"] for r in risky_parked),
                }

            # 3. PLAN BEFORE DISPATCH: save checklist to project's existing drawer (NO start notification!)
            assigned_agent = _resolve_agent_for_task(selected_task, avail_override=self.avail_override)
            needs_readonly_reviewer = bool(selected_task.get("requires_review")) or task_is_operator_approved_risky
            reviewer_agent = (
                _select_readonly_reviewer(
                    assigned_agent,
                    avail_override=self.avail_override,
                    preferred=selected_task.get("reviewer_agent"),
                )
                if needs_readonly_reviewer
                else None
            )
            agents_on_task = [assigned_agent] + ([reviewer_agent] if reviewer_agent else [])
            assert len(agents_on_task) <= MAX_AGENTS_PER_TASK

            cl_item = self._ensure_checklist_plan(project_name, selected_task, assigned_agent, run_id)
            plan_ts = self.clock()
            unknown_if_interrupted = not (
                selected_task.get("safe", True)
                and selected_task.get("reversible", True)
                and selected_task.get("repeatable", True)
            )
            run_rec = update_heartbeat_run(
                run_id,
                task_id=selected_task["id"],
                checklist_item_id=cl_item["id"],
                assigned_agent=assigned_agent,
                reviewer_agent=reviewer_agent,
                plan_saved_at=plan_ts,
                last_heartbeat_at=plan_ts,
                outcome_unknown=unknown_if_interrupted,
                updated_at=plan_ts,
            )
            run_rec = record_heartbeat_checkpoint(
                run_id,
                "plan_saved",
                ts=plan_ts,
                detail=f"Task planned for @{assigned_agent}" + (f" with read-only reviewer @{reviewer_agent}" if reviewer_agent else ""),
                verified=True,
                outcome_unknown=unknown_if_interrupted,
            )
            update_heartbeat_backlog_item(
                selected_task["id"],
                status="in_progress",
                assigned_agent=assigned_agent,
                reviewer_agent=reviewer_agent,
                checklist_item_id=cl_item["id"],
                last_run_id=run_id,
                outcome_unknown=unknown_if_interrupted,
            )
            if self.on_plan_saved is not None:
                self.on_plan_saved(run_rec, cl_item)

            # 4. Bounded execution & 2-fix diagnosis loop (healthy long runs survive hourly ticks via checkpoints!)
            step_timeout = max(10, int(fresh_cfg.get("max_run_seconds") or DEFAULT_MAX_RUN_SECONDS))
            can_retry = (
                selected_task.get("safe", True)
                and selected_task.get("reversible", True)
                and selected_task.get("repeatable", True)
                and not task_is_operator_approved_risky
            )
            max_fix_attempts = min(DEFAULT_MAX_RETRIES, max(0, int(fresh_cfg.get("max_retries", DEFAULT_MAX_RETRIES)))) if can_retry else 0
            max_attempts = 1 + max_fix_attempts  # 1 initial attempt + up to 2 distinct targeted fixes

            commands = configured_checks(project_dir) if self.test_runner is None else []
            prior_fix_strategies: list[str] = []
            diagnosis = ""
            collected_evidence: list[dict[str, Any]] = []
            verified = False
            accomplished_summary = ""
            final_blocker_reason: str | None = None
            final_test_res: dict[str, Any] | None = None
            final_review_res: dict[str, Any] | None = None
            attempts_used = 0
            fixes_attempted = 0
            baseline_total_tests: int | None = None
            baseline_skipped_tests = 0
            prior_checkpoints = list(selected_task.get("checkpoints") or [])

            for attempt in range(1, max_attempts + 1):
                cur_cfg = get_heartbeat_project(project_key)
                if not cur_cfg or not cur_cfg["enabled"]:
                    final_blocker_reason = "Heartbeat turned off during run."
                    break

                attempts_used = attempt
                is_fix = attempt > 1
                if is_fix:
                    fixes_attempted += 1
                update_heartbeat_run(
                    run_id,
                    retry_count=fixes_attempted,
                    last_heartbeat_at=self.clock(),
                    updated_at=self.clock(),
                )
                update_checklist_item(
                    project_name,
                    cl_item["id"],
                    status="in_progress",
                    increment_iteration=True,
                    heartbeat_run_id=run_id,
                )
                append_activity_log(
                    {"event": "heartbeat_attempt", "run_id": run_id, "project": project_name, "task_id": selected_task["id"], "attempt": attempt, "fix_number": fixes_attempted}
                )

                mode_hint = (
                    "Verify the existing implementation with automated tests rather than rewriting it."
                    if selected_task.get("action_kind") == "verify_only"
                    else "Complete this safe, reversible task strictly within the project's allowed files."
                )
                allowed_hint = (
                    f" Allowed files: {', '.join(selected_task['allowed_paths'])}."
                    if selected_task.get("allowed_paths")
                    else ""
                )
                cp_hint = (
                    f" Resume from last verified checkpoint: {prior_checkpoints[-1]['stage']}."
                    if prior_checkpoints and attempt == 1
                    else ""
                )
                if fixes_attempted == 1:
                    retry_hint = (
                        f" Diagnosis of failed check: {diagnosis}. "
                        "Try ONE targeted fix and retest. Never weaken, skip, or delete tests to make them pass."
                    )
                elif fixes_attempted >= 2:
                    retry_hint = (
                        f" Fix #1 did not resolve the failure ({diagnosis}). "
                        f"Prior approach: {'; '.join(prior_fix_strategies[-2:])}. "
                        "Try a DIFFERENT targeted fix strategy and retest. Never weaken, skip, or delete tests."
                    )
                else:
                    retry_hint = ""
                agent_prefix = f"@{assigned_agent} " if assigned_agent not in ("auto", "hermes") else ""
                raw_prompt = (
                    f"{agent_prefix}Heartbeat task [{selected_task['id']}] in project '{project_name}': "
                    f"{selected_task['title']}. {mode_hint} "
                    f"Done criteria: {selected_task['acceptance_criteria']}.{allowed_hint}{cp_hint}{retry_hint} "
                    "Never push, deploy, send external messages, change credentials, weaken tests, or merge automatically."
                )

                turn = dispatch_turn(
                    raw=raw_prompt,
                    project=project_key,
                    timeout=min(DEFAULT_TIMEOUT, step_timeout),
                    agent_caller=self.agent_caller or call_agent,
                    avail_override=self.avail_override,
                    approved=task_is_operator_approved_risky,
                    isolate_worktree=self.isolate_worktree,
                )
                # Pulse liveness after worker finishes so healthy long runs stay alive past hourly ticks
                record_heartbeat_checkpoint(
                    run_id,
                    f"worker_attempt_{attempt}",
                    ts=self.clock(),
                    detail=f"@{assigned_agent} completed attempt {attempt}",
                    verified=True,
                )

                update_checklist_item(project_name, cl_item["id"], status="testing", heartbeat_run_id=run_id)
                if self.test_runner is not None:
                    final_test_res = self.test_runner(project_dir, selected_task)
                elif commands:
                    final_test_res = run_checks(project_dir, commands, min(DEFAULT_TIMEOUT, step_timeout))
                else:
                    final_test_res = None

                if isinstance(final_test_res, dict) and baseline_total_tests is None:
                    if isinstance(final_test_res.get("total_tests"), int):
                        baseline_total_tests = int(final_test_res["total_tests"])
                    if isinstance(final_test_res.get("skipped"), int):
                        baseline_skipped_tests = int(final_test_res["skipped"])

                ok_replies = [r for r in turn.get("replies", []) if r.get("ok")]
                accomplished_summary = (
                    "\n\n".join(f"[{r['agent']}] {r['text']}" for r in ok_replies)
                    if ok_replies
                    else (turn.get("failover_notice") or "No agent output produced.")
                )

                weakening_err = _detect_test_weakening(
                    final_test_res,
                    baseline_total_tests,
                    baseline_skipped_tests,
                    accomplished_summary,
                )
                if weakening_err:
                    final_test_res = {**(final_test_res or {}), "passed": False, "summary": weakening_err}

                update_checklist_item(
                    project_name,
                    cl_item["id"],
                    status="reviewing",
                    test_results=final_test_res,
                    heartbeat_run_id=run_id,
                )
                final_review_res = self.reviewer(selected_task, turn, final_test_res)

                # Optional second agent: read-only reviewer for complex/risky changes (max 2 agents total; review != approval!)
                readonly_review_note: dict[str, Any] | None = None
                if final_review_res.get("approved") and reviewer_agent is not None:
                    review_prompt = (
                        f"@{reviewer_agent} READ-ONLY REVIEW (no file edits; review is NOT operator approval) "
                        f"for Heartbeat task [{selected_task['id']}] in '{project_name}': {selected_task['title']}. "
                        f"Worker (@{assigned_agent}) summary: {accomplished_summary[:800]}. "
                        f"Checks: {final_test_res}. Reply concisely with 'PASS:' or 'NEEDS_FIX: <reason>'."
                    )
                    rev_turn = dispatch_turn(
                        raw=review_prompt,
                        project=project_key,
                        timeout=min(DEFAULT_TIMEOUT, step_timeout),
                        agent_caller=self.agent_caller or call_agent,
                        avail_override=self.avail_override,
                        approved=False,
                        isolate_worktree=False,
                    )
                    rev_ok = [r for r in rev_turn.get("replies", []) if r.get("ok")]
                    rev_text = rev_ok[0]["text"] if rev_ok else "Read-only reviewer unavailable."
                    rev_passed = bool(rev_ok) and not re.match(r"^\s*(?:NEEDS_FIX|REJECT)\b", rev_text, re.I)
                    readonly_review_note = {
                        "reviewer_agent": reviewer_agent,
                        "read_only": True,
                        "is_operator_approval": False,
                        "passed": rev_passed,
                        "summary": rev_text[:600],
                    }
                    record_heartbeat_checkpoint(
                        run_id,
                        "readonly_review",
                        ts=self.clock(),
                        detail=f"@{reviewer_agent} read-only review: {'pass' if rev_passed else 'needs_fix'}",
                        verified=rev_passed,
                    )
                    if not rev_passed:
                        final_review_res = {
                            "approved": False,
                            "reviewer": reviewer_agent,
                            "reason": f"Read-only reviewer (@{reviewer_agent}) requested changes: {rev_text[:240]}",
                        }

                proposal = turn.get("proposal")
                ev_entry: dict[str, Any] = {
                    "run_id": run_id,
                    "attempt": attempt,
                    "fix_number": fixes_attempted,
                    "agents": [r["agent"] for r in ok_replies] + ([reviewer_agent] if readonly_review_note else []),
                    "worker_agent": assigned_agent,
                    "readonly_review": readonly_review_note,
                    "test_results": final_test_res,
                    "review": final_review_res,
                    "proposal_id": proposal["id"] if isinstance(proposal, dict) else None,
                    "diff_stat": proposal.get("diff_stat") if isinstance(proposal, dict) else None,
                    "raw_evidence": turn.get("evidence", [])[-4:],
                    "ts": time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime(self.clock())),
                }
                collected_evidence.append(ev_entry)

                if final_review_res.get("approved"):
                    verified = True
                    final_blocker_reason = None
                    record_heartbeat_checkpoint(
                        run_id,
                        "verified",
                        ts=self.clock(),
                        detail="Checks and review passed.",
                        verified=True,
                        outcome_unknown=False,
                    )
                    break

                failure_reason = str(final_review_res.get("reason") or accomplished_summary)
                final_blocker_reason = failure_reason
                diagnosis = failure_reason
                prior_fix_strategies.append(f"attempt {attempt}: {accomplished_summary[:140]}")
                record_heartbeat_checkpoint(
                    run_id,
                    f"check_failed_attempt_{attempt}",
                    ts=self.clock(),
                    detail=failure_reason[:200],
                    verified=False,
                )
                if not can_retry or attempt >= max_attempts:
                    break

            # 5. End-of-run update to the EXACT SAME checklist item + backlog + run + deduplicated notification
            fin_t = self.clock()
            remaining_pending = [
                t for t in list_heartbeat_backlog(project_key)
                if t["id"] != selected_task["id"] and t["status"] == "pending" and t.get("approved")
            ]
            if verified:
                next_step = (
                    f"Next queued: {remaining_pending[0]['title']}"
                    if remaining_pending
                    else "All approved backlog tasks verified."
                )
                updated_cl = update_checklist_item(
                    project_name,
                    cl_item["id"],
                    status="verified",
                    last_result=accomplished_summary,
                    evidence_entry=collected_evidence[-1] if collected_evidence else {"run_id": run_id, "summary": accomplished_summary},
                    test_results=final_test_res,
                    review_results=final_review_res,
                    clear_blocker=True,
                    next_step=next_step,
                    heartbeat_run_id=run_id,
                )
                update_heartbeat_backlog_item(
                    selected_task["id"],
                    status="verified",
                    last_run_id=run_id,
                    retry_count=fixes_attempted,
                    outcome_unknown=False,
                    clear_blocker=True,
                    next_step=next_step,
                    evidence=collected_evidence,
                )
                update_heartbeat_run(
                    run_id,
                    status="verified",
                    retry_count=fixes_attempted,
                    outcome_unknown=False,
                    summary=accomplished_summary[:800],
                    next_step=next_step,
                    evidence=collected_evidence,
                    last_heartbeat_at=fin_t,
                    finished_at=fin_t,
                    updated_at=fin_t,
                )
                upsert_heartbeat_project(project_key, project_name, last_tick_at=fin_t, last_run_id=run_id)
                _sync_project_card(project_name, project_dir, updated_cl["items"], selected_task["title"])

                notified = self._notify_once(
                    dedupe_key=f"verified:{project_key}:{selected_task['id']}",
                    project_key=project_key,
                    run_id=run_id,
                    kind="verified",
                    title=f"Hermes Verified · {project_name}",
                    message=f"Verified: {selected_task['title']}",
                )
                return {
                    "project": project_name,
                    "run_id": run_id,
                    "status": "verified",
                    "task_id": selected_task["id"],
                    "checklist_item_id": cl_item["id"],
                    "assigned_agent": assigned_agent,
                    "reviewer_agent": reviewer_agent,
                    "agents_used": agents_on_task,
                    "fixes_attempted": fixes_attempted,
                    "summary": accomplished_summary,
                    "next_step": next_step,
                    "evidence": collected_evidence,
                    "risky_parked": risky_parked,
                    "notified": notified or any(r["notified"] for r in risky_parked),
                }

            # Blocked / failed outcome after diagnosis + up to 2 targeted fixes
            blocker_msg = final_blocker_reason or "Task failed verification."
            b_sig = _blocker_signature(selected_task["id"], blocker_msg)
            unblock_guidance = (
                f"Stopped after {fixes_attempted} unsuccessful fix attempt(s). "
                f"To unblock: inspect saved evidence in the project drawer and address '{blocker_msg[:180]}'."
            )
            updated_cl = update_checklist_item(
                project_name,
                cl_item["id"],
                status="blocked",
                last_result=f"{blocker_msg}\n{unblock_guidance}",
                evidence_entry=collected_evidence[-1] if collected_evidence else {"run_id": run_id, "summary": blocker_msg},
                test_results=final_test_res,
                review_results=final_review_res,
                blocker_reason=blocker_msg,
                next_step=unblock_guidance,
                heartbeat_run_id=run_id,
            )
            update_heartbeat_backlog_item(
                selected_task["id"],
                status="blocked",
                last_run_id=run_id,
                retry_count=fixes_attempted,
                blocker_signature=b_sig,
                blocker_reason=blocker_msg,
                next_step=unblock_guidance,
                evidence=collected_evidence,
            )
            update_heartbeat_run(
                run_id,
                status="blocked",
                retry_count=fixes_attempted,
                summary=accomplished_summary[:800],
                blocker_reason=blocker_msg,
                next_step=unblock_guidance,
                evidence=collected_evidence,
                last_heartbeat_at=fin_t,
                finished_at=fin_t,
                updated_at=fin_t,
            )
            upsert_heartbeat_project(project_key, project_name, last_tick_at=fin_t, last_run_id=run_id)
            _sync_project_card(project_name, project_dir, updated_cl["items"], selected_task["title"])

            notified = self._notify_once(
                dedupe_key=f"blocker:{project_key}:{selected_task['id']}:{b_sig}",
                project_key=project_key,
                run_id=run_id,
                kind="blocker",
                title=f"Hermes Blocker · {project_name}",
                message=f"Blocked on {selected_task['title']}: {blocker_msg[:160]}",
            )
            return {
                "project": project_name,
                "run_id": run_id,
                "status": "blocked",
                "task_id": selected_task["id"],
                "checklist_item_id": cl_item["id"],
                "assigned_agent": assigned_agent,
                "reviewer_agent": reviewer_agent,
                "agents_used": agents_on_task,
                "fixes_attempted": fixes_attempted,
                "blocker_reason": blocker_msg,
                "next_step": unblock_guidance,
                "evidence": collected_evidence,
                "risky_parked": risky_parked,
                "notified": notified or any(r["notified"] for r in risky_parked),
            }
        finally:
            if acquired_sem:
                self._global_sem.release()
            with self._local_active_lock:
                self._local_active_projects.pop(project_key, None)

    def tick(self, *, force: bool = False) -> list[dict[str, Any]]:
        """Run one scheduler tick across all enabled projects only. Disabled projects are untouched."""
        enabled_projects = list_heartbeat_projects(enabled_only=True)
        results: list[dict[str, Any]] = []
        for proj in enabled_projects:
            try:
                res = self.run_project_tick(proj["project_name"], force=force)
            except Exception as exc:  # noqa: BLE001
                log_event("heartbeat_tick_error", project=proj["project_name"], error=str(exc))
                res = {"project": proj["project_name"], "status": "error", "error": str(exc), "notified": False}
            results.append(res)
        return results


class HeartbeatScheduler:
    """Optional background loop. Stays OFF by default until HERMES_HEARTBEAT_SCHEDULER_ENABLED=1."""

    def __init__(self, engine: HeartbeatEngine | None = None, poll_seconds: float = 60.0) -> None:
        self.engine = engine or HeartbeatEngine()
        self.poll_seconds = max(5.0, float(poll_seconds))
        self._stop = threading.Event()
        self._thread: threading.Thread | None = None

    @property
    def running(self) -> bool:
        return self._thread is not None and self._thread.is_alive()

    def start(self) -> bool:
        if self.running:
            return False
        self._stop.clear()
        self._thread = threading.Thread(target=self._loop, name="hermes-heartbeat-scheduler", daemon=True)
        self._thread.start()
        log_event("heartbeat_scheduler_started", poll_seconds=self.poll_seconds)
        return True

    def stop(self) -> None:
        self._stop.set()
        if self._thread is not None:
            self._thread.join(timeout=2.0)
            self._thread = None

    def _loop(self) -> None:
        while not self._stop.is_set():
            try:
                self.engine.tick(force=False)
            except Exception as exc:  # noqa: BLE001
                log_event("heartbeat_scheduler_loop_error", error=str(exc))
            self._stop.wait(timeout=self.poll_seconds)


HEARTBEAT_ENGINE = HeartbeatEngine()
HEARTBEAT_SCHEDULER = HeartbeatScheduler(engine=HEARTBEAT_ENGINE)


def startup_heartbeat() -> int:
    """Recover interrupted runs on startup; keep scheduler OFF unless explicitly enabled."""
    recovered = recover_interrupted_heartbeat_runs()
    if is_scheduler_enabled():
        HEARTBEAT_SCHEDULER.start()
    return recovered


def _parse_plan_steps_and_dependencies(
    plan_text: str,
    fallback_spec: str,
    max_items: int = 6,
) -> list[tuple[str, list[int]]]:
    """Extract ordered (title, dep_indices) from planner text, serializing explicit deps and shared files."""
    raw_steps: list[tuple[str, list[int]]] = []
    for line in str(plan_text).splitlines():
        m = re.match(r"^\s*(?:[-*]|\d+[.)])\s+(.+)$", line)
        if not m:
            continue
        candidate = m.group(1).strip()
        if not candidate or candidate.lower().startswith(("winner:", "winning approach:", "rationale:", "unresolved", "next executable")):
            continue
        dep_indices: list[int] = []
        dep_match = re.search(r"\[(?:after|depends(?:\s+on)?)\s*:\s*([^\]]+)\]", candidate, re.IGNORECASE)
        if dep_match:
            for num in re.findall(r"\d+", dep_match.group(1)):
                idx = int(num) - 1
                if 0 <= idx < len(raw_steps) and idx not in dep_indices:
                    dep_indices.append(idx)
            candidate = (candidate[:dep_match.start()] + candidate[dep_match.end():]).strip()
        if candidate:
            raw_steps.append((candidate[:160], dep_indices))
        if len(raw_steps) >= max_items:
            break
    if not raw_steps:
        return [(fallback_spec[:160], [])]

    # Prevent parallel edit collisions when two steps name the same file
    file_owner: dict[str, int] = {}
    resolved: list[tuple[str, list[int]]] = []
    for idx, (title, deps) in enumerate(raw_steps):
        merged_deps = list(deps)
        for fname in re.findall(r"\b[\w./-]+\.(?:py|js|ts|tsx|html|css|json|md|swift)\b", title.lower()):
            prev_idx = file_owner.get(fname)
            if prev_idx is not None and prev_idx < idx and prev_idx not in merged_deps:
                merged_deps.append(prev_idx)
            file_owner[fname] = idx
        resolved.append((title, merged_deps))
    return resolved


def plan_project_from_spec(
    project_name: str,
    spec: str,
    *,
    local_first: bool = True,
    max_parallel: int = 2,
    timeout: int = 120,
    goal_id: str | None = None,
    on_event: Callable[[dict[str, Any]], None] | None = None,
    agent_caller: Callable[[str, str, int, Path | None], tuple[bool, str]] | None = None,
    avail_override: list[str] | None = None,
    test_runner: Callable[[Path, dict[str, Any]], dict[str, Any]] | None = None,
    reviewer: Callable[[dict[str, Any], dict[str, Any], dict[str, Any] | None], dict[str, Any]] | None = None,
) -> dict[str, Any]:
    """Decompose a project spec into checklist tasks and execute them local-first in parallel."""
    import checklist

    clean_spec = (spec or "").strip()
    if not clean_spec:
        raise ValueError("Project spec cannot be empty.")

    project_path = str(checklist.ensure_project_ready(project_name))
    pool = avail_override if avail_override is not None else available_agents()
    explicit_debate = "debate" in clean_spec.lower() or not local_first
    if not explicit_debate and "local" in pool:
        plan_agents = ["local"]
    else:
        plan_agents = [a for a in ("local", "claude", "codex", "gemini") if a in pool][:2]
    if on_event:
        agents_meta = [
            {"id": a, "label": a.capitalize(), "family": "emerald" if a == "local" else a}
            for a in (plan_agents or ["local"])
        ]
        on_event({"event": "run.started", "data": {"agents": agents_meta}})
        if len(plan_agents) >= 2:
            on_event({"event": "debate.started", "data": {}})
        for a in (plan_agents or ["local"]):
            on_event({"event": "agent.started", "data": {"agent": a, "stage": "draft"}})
    chunk_seen: dict[str, int] = {}

    def _emit_chunk(agent: str, cumulative_text: str) -> None:
        if not on_event:
            return
        cur_len = len(cumulative_text or "")
        prev_len = chunk_seen.get(agent, 0)
        delta = cur_len - prev_len
        if delta > 0:
            chunk_seen[agent] = cur_len
            on_event({"event": "agent.delta", "data": {"agent": agent, "chars": delta}})

    prompt = (
        f"Break this project specification into 1 to 4 concrete, ordered implementation tasks (one bullet per line starting with '- '):\n\n{clean_spec}"
    )
    if len(plan_agents) >= 2:
        plan_res = dispatch_turn(
            raw=f"{' '.join('@' + a for a in plan_agents)} {prompt}",
            project=project_path,
            mode="debate",
            timeout=timeout,
            agent_caller=agent_caller,
            avail_override=pool,
            on_chunk=_emit_chunk if on_event else None,
        )
        plan_text = (plan_res.get("verdict") or {}).get("summary") or plan_res.get("consolidated", {}).get("text", "")
    else:
        plan_res = dispatch_turn(
            raw=f"@{plan_agents[0]} {prompt}" if plan_agents else prompt,
            project=project_path,
            timeout=timeout,
            agent_caller=agent_caller,
            avail_override=pool,
            on_chunk=_emit_chunk if on_event else None,
        )
        plan_text = plan_res.get("consolidated", {}).get("text", "")

    parsed_steps = _parse_plan_steps_and_dependencies(str(plan_text), clean_spec, max_items=6)
    titles = [t for t, _ in parsed_steps]
    if on_event:
        for a in (plan_agents or ["local"]):
            on_event({"event": "agent.delta", "data": {"agent": a, "chars": len(str(plan_text))}})
            on_event({"event": "agent.finished", "data": {"agent": a, "stage": "draft"}})

    created_items: list[dict[str, Any]] = []
    for title, dep_indices in parsed_steps:
        dep_ids = [created_items[di]["id"] for di in dep_indices if 0 <= di < len(created_items)]
        one = checklist.add_checklist_items(
            project_name,
            [title],
            agent="auto",
            dependencies=dep_ids,
            goal_id=goal_id,
        )
        created_items.extend(one.get("created") or [])
    added = {"created": created_items}
    wt_handle = None
    try:
        import worktree_sandbox
        if (Path(project_path) / ".git").is_dir():
            wt_handle = worktree_sandbox.create_worktree_for_task(
                project_dir=Path(project_path),
                task_hint=goal_id or project_name,
                task_id=goal_id,
            )
    except Exception:
        wt_handle = None

    if on_event:
        on_event({"event": "agent.started", "data": {"agent": "local" if local_first else (plan_agents[0] if plan_agents else "local"), "stage": "revise"}})
    exec_res = checklist.run_parallel_checklist_items(
        project_name,
        max_parallel=max_parallel,
        timeout=timeout,
        agent_caller=agent_caller,
        avail_override=pool,
        test_runner=test_runner,
        reviewer=reviewer,
        local_first=local_first,
        on_chunk=_emit_chunk if on_event else None,
    )
    staged_prop = None
    if wt_handle is not None:
        try:
            import worktree_sandbox
            staged_prop = worktree_sandbox.finalize_worktree(
                wt_handle,
                conversation_id="default",
                summary=clean_spec[:160],
            )
        except Exception:
            staged_prop = None
    if on_event:
        results = exec_res.get("results") or []
        on_event({"event": "agent.finished", "data": {"agent": "local" if local_first else (plan_agents[0] if plan_agents else "local"), "stage": "revise"}})
        on_event({"event": "verify.started", "data": {"total": max(1, len(results))}})
        passed_n = 0
        for r in results:
            ok = r.get("status") == "verified"
            if ok:
                passed_n += 1
            on_event({"event": "check.result", "data": {"total": max(1, len(results)), "ok": ok}})
        if results and passed_n == len(results):
            on_event({"event": "verify.passed", "data": {"passed": passed_n, "total": len(results)}})
        else:
            on_event({"event": "verify.failed", "data": {"passed": passed_n, "total": max(1, len(results))}})
            on_event({"event": "run.failed", "data": {"reason": f"{passed_n} of {max(1, len(results))} tasks verified"}})
    return {
        "project": project_name,
        "goal_id": goal_id,
        "local_first": local_first,
        "planned_titles": titles[:6],
        "added_count": len(added.get("created") or []),
        "created_ids": [c["id"] for c in (added.get("created") or [])],
        "execution": exec_res,
        "proposal": staged_prop,
    }


def clarify_goal(
    goal: str,
    *,
    project_name: str | None = None,
    agent_caller: Callable[[str, str, int, Path | None], tuple[bool, str]] | None = None,
    avail_override: list[str] | None = None,
    timeout: int = 30,
) -> dict[str, Any]:
    """Generate 5 multiple-choice clarification questions for a goal, recommended option first."""
    clean_goal = (goal or "").strip()
    if not clean_goal:
        raise ValueError("Goal cannot be empty.")

    target_project = project_name or get_pilot_project_name()
    pool = avail_override if avail_override is not None else available_agents()
    agent = "local" if "local" in pool else (pool[0] if pool else None)
    questions: list[dict[str, Any]] = []

    if agent:
        prompt = (
            f"@{agent} A user wants to achieve this goal in project '{target_project}': {clean_goal}\n"
            "Ask 5 short multiple-choice questions to clarify scope, architecture, edge cases, testing, and delivery. "
            "Return ONLY valid JSON: {\"questions\": [{\"id\": \"q1\", \"question\": \"...\", \"options\": [\"<Recommended option> (Recommended)\", \"<Alt 1>\", \"<Alt 2>\"]}]}"
        )
        try:
            res = dispatch_turn(
                raw=prompt,
                timeout=timeout,
                agent_caller=agent_caller,
                avail_override=pool,
                isolate_worktree=False,
            )
            text = str(res.get("consolidated", {}).get("text", "")).strip()
            m = re.search(r"\{.*\}", text, re.S)
            if m:
                parsed = json.loads(m.group(0))
                for idx, q in enumerate((parsed.get("questions") or [])[:5]):
                    opts = [str(o).strip() for o in (q.get("options") or []) if str(o).strip()]
                    if q.get("question") and len(opts) >= 2:
                        questions.append({
                            "id": str(q.get("id") or f"q{idx + 1}"),
                            "question": str(q["question"]).strip(),
                            "options": opts[:4],
                        })
        except Exception:  # noqa: BLE001
            questions = []

    fallback_questions = [
        {
            "id": "routing",
            "question": "How should Hermes execute this goal?",
            "options": [
                "Local-first (@local) with @claude escalation (Recommended)",
                "Local only (@local, $0 cost)",
                "Frontier model directly (@claude)",
            ],
        },
        {
            "id": "scope",
            "question": "What scope should the first deliverable target?",
            "options": [
                "Minimal working slice end-to-end (Recommended)",
                "Full feature set with all edge cases",
                "Prototype / spike only",
            ],
        },
        {
            "id": "verification",
            "question": "What verification gate is required before completion?",
            "options": [
                "Automated unit/integration tests passing (Recommended)",
                "Smoke check + manual review",
                "Tests + independent @claude code review",
            ],
        },
        {
            "id": "isolation",
            "question": "How should changes be staged?",
            "options": [
                "Isolated git worktree with Approve & Merge (Recommended)",
                "Parallel worktrees per checklist task",
                "Direct branch commit without auto-merge",
            ],
        },
        {
            "id": "delivery",
            "question": "How should progress & delivery be handled?",
            "options": [
                "Plan tasks, verify & notify once when ready (Recommended)",
                "Queue tasks into Heartbeat for hourly progress",
                "Plan checklist only without running yet",
            ],
        },
    ]
    existing_ids = {q["id"] for q in questions}
    for fb in fallback_questions:
        if len(questions) >= 5:
            break
        if fb["id"] not in existing_ids:
            questions.append(fb)
            existing_ids.add(fb["id"])

    return {"goal": clean_goal, "project": target_project, "questions": questions[:5]}
