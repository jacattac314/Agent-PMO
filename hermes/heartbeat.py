"""Opt-in hourly Heartbeat pilot scheduler with checkpoints, stall recovery, two-fix stop, and single alerts."""

from __future__ import annotations

import datetime as dt
import threading
import time
from pathlib import Path
from typing import Any, Callable

from hermes.policy import Decision, PolicyEngine, PolicyRequest, State
from hermes.providers import AgentProvider
from hermes.storage import HermesStore
from hermes.verification import last_json


class HeartbeatScheduler:
    """Enforces all Hermes Heartbeat pilot guarantees (off by default, 1 task, <=2 agents, 2-fix stop)."""

    MAX_FAILED_FIXES = 2

    def __init__(
        self,
        *,
        store: HermesStore,
        policy: PolicyEngine,
        worker_provider: AgentProvider,
        reviewer_provider: AgentProvider,
        scheduler_enabled: bool = False,
        clock: Callable[[], dt.datetime] | None = None,
        notify_fn: Callable[[str, dict[str, Any]], bool] | None = None,
        check_fn: Callable[[Path], tuple[bool, str]] | None = None,
        delivery: Any = None,
        digest_fn: Callable[[], Any] | None = None,
    ) -> None:
        if worker_provider.name == reviewer_provider.name:
            raise ValueError("Heartbeat reviewer agent must be distinct from the implementing worker agent")
        self.store = store
        self.policy = policy
        self.worker = worker_provider
        self.reviewer = reviewer_provider
        self.scheduler_enabled = scheduler_enabled
        self.clock = clock or (lambda: dt.datetime.now(dt.timezone.utc))
        self.notify_fn = notify_fn
        self.check_fn = check_fn
        self.delivery = delivery  # hermes.controller.DeliveryController, for projects run from the system of record
        self.digest_fn = digest_fn
        self._running: dict[str, threading.Thread] = {}

    def start(self, projects: Callable[[], list[Path]], *, device: str, interval: float = 3600.0, poll: float = 300.0) -> threading.Event:
        """Tick every enabled project now and then every `interval` seconds, until the returned event is set.

        A project run from the system of record is checked every `poll` seconds instead. That check only reads the
        record: no agent starts unless a task is ready.
        """
        stop = threading.Event()

        def one(path: Path) -> None:
            try:
                while not stop.is_set():
                    result = self.tick(path.name, device=device, repo_path=path)
                    # Every pass here finished a task, so this ends when nothing more can start.
                    if result["status"] != "delivered" or not result.get("next"):
                        break
            except Exception as exc:
                self.store.append_audit(event_type="heartbeat_error", actor="hermes", project=path.name, details={"error": type(exc).__name__})

        def loop() -> None:
            due: dict[bool, float] = {True: 0.0, False: 0.0}  # by whether the project has a system of record
            while not stop.is_set():
                if self.digest_fn is not None:
                    try:
                        self.digest_fn()
                    except Exception as exc:
                        self.store.append_audit(event_type="digest_error", actor="hermes", details={"error": type(exc).__name__})
                now = time.monotonic()
                now_due = {kind for kind, at in due.items() if now >= at}
                due.update({kind: now + (poll if kind else interval) for kind in now_due})
                for path in projects() if now_due else []:
                    if (self.delivery is not None and self.delivery.handles(path.name)) not in now_due:
                        continue
                    busy = self._running.get(path.name)
                    if self.store.get_heartbeat_state(path.name)["enabled"] and not (busy and busy.is_alive()):
                        worker = threading.Thread(target=one, args=(path,), daemon=True)
                        worker.start()  # before it is listed, so nobody finds a thread that has not started
                        self._running[path.name] = worker
                stop.wait(min(interval, poll, 60.0))  # wakes each minute so the 08:00 digest is on time

        if self.scheduler_enabled:
            threading.Thread(target=loop, daemon=True, name="hermes-heartbeat").start()
        return stop

    def set_project_enabled(self, project: str, enabled: bool) -> dict[str, Any]:
        st = self.store.get_heartbeat_state(project)
        st["enabled"] = bool(enabled)
        self.store.save_heartbeat_state(st)
        return st

    def _emit_once(self, event_key: str, payload: dict[str, Any]) -> bool:
        if not self.store.record_notification_once(event_key, "heartbeat", payload):
            return False
        if self.notify_fn is not None:
            self.notify_fn(event_key, payload)
        return True

    def tick(
        self,
        project: str,
        *,
        device: str = "mac-studio",
        repo_path: Path | None = None,
        action: str = "run_tests",
    ) -> dict[str, Any]:
        """Run a single hourly Heartbeat tick for one project."""
        now = self.clock()
        now_iso = now.strftime("%Y-%m-%dT%H:%M:%SZ")
        hb = self.store.get_heartbeat_state(project)

        if not self.scheduler_enabled or not hb["enabled"]:
            return {"status": "disabled", "project": project, "notified": False}

        if self.delivery is not None and self.delivery.handles(project):
            if repo_path is None:
                return {"status": "blocked", "project": project, "blocker": "no repository path", "notified": False}
            result = self.delivery.tick(project, repo_path=repo_path, device=device)
            hb = self.store.get_heartbeat_state(project)
            hb["last_tick_at"] = now_iso
            hb["checkpoint"] = {"stage": result["status"], "task_id": result.get("task_id", "")}
            self.store.save_heartbeat_state(hb)
            return result

        # Check for interrupted/stalled active job — never blindly replay unknown side effects.
        if hb["active_job_id"]:
            active_job = self.store.get_job(hb["active_job_id"])
            if active_job and active_job["state"] == State.INTERRUPTED.value:
                blocker = f"job {active_job['job_id']} interrupted mid-run; manual review required (no blind replay)"
                notified = self._emit_once(
                    f"hb-stall:{project}:{active_job['job_id']}",
                    {"type": "blocker", "project": project, "message": blocker},
                )
                hb["last_blocker"] = blocker
                hb["last_tick_at"] = now_iso
                self.store.save_heartbeat_state(hb)
                return {"status": "blocked_stalled", "project": project, "blocker": blocker, "notified": notified}

        # Enforce two-fix stop without weakening tests.
        if hb["consecutive_failures"] >= self.MAX_FAILED_FIXES:
            blocker = hb["last_blocker"] or f"stopped after {self.MAX_FAILED_FIXES} failed fix attempts; tests untouched"
            notified = False
            if not hb["last_blocker"]:
                notified = self._emit_once(
                    f"hb-two-fix:{project}:{hb['consecutive_failures']}",
                    {"type": "blocker", "project": project, "message": blocker},
                )
            hb["last_blocker"] = blocker
            hb["last_tick_at"] = now_iso
            self.store.save_heartbeat_state(hb)
            return {"status": "stopped_two_fix_limit", "project": project, "blocker": blocker, "notified": notified}

        # Find next pending checklist item (pilot limit: 1 active task).
        items = self.store.list_checklist(project)
        pending = next((i for i in items if i["status"] == "pending"), None)
        if not pending:
            hb["last_tick_at"] = now_iso
            self.store.save_heartbeat_state(hb)
            return {"status": "idle", "project": project, "notified": False}

        if self.check_fn is None or repo_path is None:
            blocker = "no operator-configured checks, so nothing here could be verified"
            notified = self._emit_once(f"hb-no-checks:{project}", {"type": "blocker", "project": project, "message": blocker})
            hb["last_blocker"], hb["last_tick_at"] = blocker, now_iso
            self.store.save_heartbeat_state(hb)
            return {"status": "blocked_no_checks", "project": project, "blocker": blocker, "notified": notified}

        # 1. Plan before dispatching.
        plan_res = self.worker.plan(
            f"Plan checklist step [{pending['id']}]: {pending['title']}",
            project=project,
            cwd=str(repo_path or "."),
        )
        if not plan_res.ok:
            hb["consecutive_failures"] += 1
            hb["last_tick_at"] = now_iso
            blocker = f"planning failed for {pending['id']}: {plan_res.error}"
            notified = self._emit_once(
                f"hb-plan-fail:{project}:{pending['id']}:{hb['consecutive_failures']}",
                {"type": "blocker", "project": project, "message": blocker},
            )
            hb["last_blocker"] = blocker
            self.store.save_heartbeat_state(hb)
            return {"status": "plan_failed", "project": project, "blocker": blocker, "notified": notified}

        # 2. Check deterministic policy gate outside the model.
        pol = self.policy.evaluate(
            PolicyRequest(
                action=action,
                project=project,
                device=device,
                project_path=str(repo_path) if repo_path else None,
            )
        )
        job, _ = self.store.create_or_get_job(
            project=project,
            node_id=device,
            action=action,
            payload={"item_id": pending["id"], "title": pending["title"], "plan": plan_res.output[:400]},
            sensitive=pol.sensitive,
            state=State.QUEUED.value,
            idempotency_key=f"hb:{project}:{pending['id']}:{action}",
        )

        if pol.decision == Decision.DENY:
            self.store.update_job(job["job_id"], state=State.DENIED.value, error=pol.reason)
            blocker = f"policy denied {action}: {pol.reason}"
            notified = self._emit_once(
                f"hb-deny:{project}:{job['job_id']}",
                {"type": "blocker", "project": project, "message": blocker},
            )
            hb["last_blocker"] = blocker
            hb["last_tick_at"] = now_iso
            self.store.save_heartbeat_state(hb)
            return {"status": "denied", "project": project, "job_id": job["job_id"], "notified": notified}

        if pol.decision == Decision.REQUIRE_APPROVAL:
            # Check if an approval already exists and was granted by a human operator.
            existing_apr = self.store.get_approval(job["approval_id"]) if job["approval_id"] else None
            ok_apr, _ = self.policy.validate_approval(existing_apr, job=job, now=now)
            if not ok_apr:
                apr = existing_apr or self.store.create_approval(
                    job_id=job["job_id"],
                    action=action,
                    project=project,
                    device=device,
                    payload_hash=job["payload_hash"],
                    now=now,
                )
                self.store.update_job(job["job_id"], state=State.APPROVAL.value, approval_id=apr["approval_id"])
                blocker = f"waiting for human approval ({apr['approval_id']}) on {action} for {pending['id']}"
                notified = self._emit_once(
                    f"hb-approval:{apr['approval_id']}",
                    {"type": "approval_required", "project": project, "approval_id": apr["approval_id"], "message": blocker},
                )
                hb["last_blocker"] = blocker
                hb["last_tick_at"] = now_iso
                hb["checkpoint"] = {"stage": "awaiting_approval", "item_id": pending["id"], "approval_id": apr["approval_id"]}
                self.store.save_heartbeat_state(hb)
                return {
                    "status": "awaiting_approval",
                    "project": project,
                    "job_id": job["job_id"],
                    "approval_id": apr["approval_id"],
                    "notified": notified,
                }

        # 3. Execute with 1 worker + 1 independent read-only reviewer (review is NOT approval).
        self.store.update_job(job["job_id"], state=State.RUNNING.value)
        hb["active_job_id"] = job["job_id"]
        hb["checkpoint"] = {"stage": "executing", "item_id": pending["id"], "started_at": now_iso}
        self.store.save_heartbeat_state(hb)

        exec_res = self.worker.execute(
            f"Execute checklist step [{pending['id']}]: {pending['title']}\nPlan:\n{plan_res.output[:800]}",
            project=project,
            cwd=str(repo_path or "."),
        )
        review_res = self.reviewer.plan(
            f"Read-only independent review of {self.worker.name} output for [{pending['id']}]:\n{exec_res.output[:1200]}\n"
            'Read the files yourself. End with one JSON object: {"verdict": "approve" or "reject", "reason": "..."}',
            project=project,
            cwd=str(repo_path or "."),
        )

        # 4. Deterministic verification outside both models.
        checks_passed, check_detail = self.check_fn(repo_path)
        verdict = (last_json(review_res.output, "verdict") or {}) if review_res.ok else {}
        approved = verdict.get("verdict") == "approve"
        if checks_passed and not approved:
            check_detail = f"the reviewer did not approve: {str(verdict.get('reason', 'no readable verdict'))[:300]}"

        verified = exec_res.ok and checks_passed and approved
        if verified:
            self.store.update_job(
                job["job_id"],
                state=State.VERIFIED.value,
                evidence={
                    "worker": self.worker.name,
                    "reviewer": self.reviewer.name,
                    "review_note": review_res.output[:500],
                    "review_is_approval": False,
                    "check_detail": check_detail,
                },
            )
            self.store.update_checklist_item(
                project,
                pending["id"],
                status="verified",
                last_result=exec_res.output,
                evidence={"job_id": job["job_id"], "reviewer": self.reviewer.name, "check_detail": check_detail},
            )
            hb["active_job_id"] = ""
            hb["consecutive_failures"] = 0
            hb["last_blocker"] = ""
            hb["last_tick_at"] = now_iso
            hb["checkpoint"] = {"stage": "verified", "item_id": pending["id"], "job_id": job["job_id"]}
            self.store.save_heartbeat_state(hb)
            notified = self._emit_once(
                f"hb-verified:{job['job_id']}",
                {"type": "verified", "project": project, "item_id": pending["id"], "message": f"Verified {pending['title']}"},
            )
            return {
                "status": "verified",
                "project": project,
                "job_id": job["job_id"],
                "item_id": pending["id"],
                "reviewer": self.reviewer.name,
                "notified": notified,
            }

        # Failed execution or check — increment consecutive_failures toward the 2-fix stop.
        hb["active_job_id"] = ""
        hb["consecutive_failures"] += 1
        hb["last_tick_at"] = now_iso
        err = exec_res.error or check_detail or "verification failed"
        self.store.update_job(job["job_id"], state=State.FAILED.value, error=err)
        hb["checkpoint"] = {
            "stage": "failed_attempt",
            "item_id": pending["id"],
            "consecutive_failures": hb["consecutive_failures"],
        }
        if hb["consecutive_failures"] >= self.MAX_FAILED_FIXES:
            blocker = f"stopped after {self.MAX_FAILED_FIXES} failed fixes on {pending['id']}: {err}"
            hb["last_blocker"] = blocker
            self.store.save_heartbeat_state(hb)
            notified = self._emit_once(
                f"hb-two-fix:{project}:{pending['id']}",
                {"type": "blocker", "project": project, "message": blocker},
            )
            return {
                "status": "stopped_two_fix_limit",
                "project": project,
                "job_id": job["job_id"],
                "blocker": blocker,
                "notified": notified,
            }

        self.store.save_heartbeat_state(hb)
        return {
            "status": "retry_scheduled",
            "project": project,
            "job_id": job["job_id"],
            "consecutive_failures": hb["consecutive_failures"],
            "notified": False,
        }
