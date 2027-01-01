"""Hub-to-worker node_id dispatcher with offline queueing, reconnect revalidation, and idempotent delivery."""

from __future__ import annotations

import datetime as dt
import json
import urllib.error
import urllib.parse
import urllib.request
from typing import Any, Callable

from hermes.notifications import NotificationDispatcher
from hermes.policy import Decision, PolicyEngine, PolicyRequest, State, resolve_project_by_name
from hermes.redaction import redact_text
from hermes.router import MultiAgentRouter
from hermes.storage import HermesStore
from hermes.telemetry import HermesTracer, format_traceparent

_MAX_HTTP_RESPONSE_BYTES = 2 * 1024 * 1024


def _build_no_redirect_http_opener() -> urllib.request.OpenerDirector:
    """Opener supporting only http/https with redirects and file/ftp handlers disabled."""
    opener = urllib.request.OpenerDirector()
    opener.add_handler(urllib.request.HTTPHandler())
    opener.add_handler(urllib.request.HTTPSHandler())
    opener.add_handler(urllib.request.HTTPDefaultErrorHandler())
    opener.add_handler(urllib.request.HTTPErrorProcessor())
    return opener


_NO_REDIRECT_HTTP_OPENER = _build_no_redirect_http_opener()


class NodeDispatcher:
    """Routes turns and scoped jobs to the local hub or remote worker nodes (MacBook, Surface)."""

    def __init__(
        self,
        *,
        hub_node_id: str,
        store: HermesStore,
        policy: PolicyEngine,
        local_router: MultiAgentRouter,
        node_auth_token: str = "",
        notifier: NotificationDispatcher | None = None,
        tracer: HermesTracer | None = None,
        http_call: Callable[[str, str, dict[str, Any] | None, dict[str, str], int], tuple[int, dict[str, Any]]] | None = None,
        clock: Callable[[], dt.datetime] | None = None,
    ) -> None:
        self.hub_node_id = hub_node_id
        self.store = store
        self.policy = policy
        self.local_router = local_router
        self.node_auth_token = node_auth_token
        self.notifier = notifier
        self.tracer = tracer or HermesTracer(store)
        self.http_call = http_call or self._default_http_call
        self.clock = clock or (lambda: dt.datetime.now(dt.timezone.utc))

    @staticmethod
    def _default_http_call(
        method: str,
        url: str,
        payload: dict[str, Any] | None,
        headers: dict[str, str],
        timeout: int,
    ) -> tuple[int, dict[str, Any]]:
        parsed = urllib.parse.urlparse(str(url or "").strip())
        if parsed.scheme not in ("http", "https") or not parsed.netloc:
            raise ValueError(f"disallowed or invalid worker URL scheme '{parsed.scheme}'")
        data = json.dumps(payload).encode("utf-8") if payload is not None else None
        req_headers = dict(headers)
        if data is not None:
            req_headers.setdefault("Content-Type", "application/json")
        req = urllib.request.Request(url, data=data, headers=req_headers, method=method)
        try:
            with _NO_REDIRECT_HTTP_OPENER.open(req, timeout=timeout) as resp:
                raw_bytes = resp.read(_MAX_HTTP_RESPONSE_BYTES + 1)
                if len(raw_bytes) > _MAX_HTTP_RESPONSE_BYTES:
                    raise ValueError("worker HTTP response exceeded 2 MiB size limit")
                raw = raw_bytes.decode("utf-8", errors="replace")
                return int(resp.status), json.loads(raw) if raw else {}
        except urllib.error.HTTPError as exc:
            raw_bytes = exc.read(_MAX_HTTP_RESPONSE_BYTES)
            raw = raw_bytes.decode("utf-8", errors="replace")
            try:
                body = json.loads(raw) if raw else {"detail": str(exc)}
            except Exception:
                body = {"detail": redact_text(raw[:300])}
            return int(exc.code), body

    def _auth_headers(self) -> dict[str, str]:
        return {"Authorization": f"Bearer {self.node_auth_token}"} if self.node_auth_token else {}

    def probe_node_health(self, node_id: str, *, timeout: int = 4) -> dict[str, Any]:
        node = self.store.get_node(node_id)
        if not node:
            raise KeyError(f"Unknown node_id '{node_id}'")
        if node_id == self.hub_node_id or node.get("role") == "hub":
            self.store.set_node_status(node_id, online=True)
            return {
                "ok": True,
                "node_id": node_id,
                "role": "hub",
                "platform": node.get("platform", "macos"),
                "online": True,
            }
        url = node["url"].rstrip("/") + "/health"
        try:
            status, body = self.http_call("GET", url, None, self._auth_headers(), timeout)
            online = status == 200 and bool(body.get("ok"))
            err = "" if online else str(body.get("detail", f"HTTP {status}"))
            self.store.set_node_status(node_id, online=online, last_error=err)
            return {
                "ok": online,
                "node_id": node_id,
                "http_status": status,
                "online": online,
                "platform": body.get("platform", node.get("platform")),
                "details": body,
                "error": err,
            }
        except Exception as exc:
            err = f"unreachable: {type(exc).__name__}"
            self.store.set_node_status(node_id, online=False, last_error=err)
            return {"ok": False, "node_id": node_id, "online": False, "error": err}

    def forward_chat_turn(
        self,
        *,
        node_id: str | None,
        message: str,
        project: str = "",
        cwd: str = ".",
        explicit_agents: list[str] | None = None,
        mode: str = "coordinate",
        timeout: int = 120,
        sender: str = "operator",
    ) -> dict[str, Any]:
        """Forward a `/chat/send` turn to the hub or a selected remote worker (`node_id`)."""
        target_id = (node_id or self.hub_node_id).strip()
        if target_id == self.hub_node_id:
            return self.local_router.dispatch_turn(
                message=message,
                project=project,
                cwd=cwd,
                explicit_agents=explicit_agents,
                mode=mode,
                timeout=timeout,
                sender=sender,
            )

        node = self.store.get_node(target_id)
        if not node:
            raise KeyError(f"Unknown node_id '{target_id}'")

        # Enforce policy before forwarding to remote worker.
        if project:
            pol = self.policy.evaluate(PolicyRequest(action="chat_read", project=project, device=target_id))
            if pol.decision == Decision.DENY:
                self.store.append_audit(
                    event_type="remote_chat_denied",
                    actor=sender,
                    project=project,
                    node_id=target_id,
                    details={"reason": pol.reason},
                )
                raise PermissionError(pol.reason)

        with self.tracer.span("forward_chat_turn", node_id=target_id, project=project) as span:
            url = node["url"].rstrip("/") + "/chat/send"
            payload = {
                "message": message,
                "project": project,
                "agents": explicit_agents,
                "mode": mode,
                "timeout": timeout,
            }
            try:
                headers = {**self._auth_headers(), "traceparent": format_traceparent(span.trace_id, span.span_id)}
                status, body = self.http_call("POST", url, payload, headers, timeout)
                span.exit_code = 0 if status == 200 else status
                if status == 200:
                    self.store.set_node_status(target_id, online=True)
                    # Mirror summary into hub transcript so phone/desktop stay unified.
                    self.store.add_message(role="user", sender=sender, content=message, project=project, node_id=target_id)
                    self.store.add_message(
                        role="assistant",
                        sender="hermes",
                        content=str(body.get("summary", "")),
                        project=project,
                        node_id=target_id,
                        details={"forwarded_to": target_id, "details": body.get("details", [])},
                    )
                    return {**body, "forwarded_to": target_id, "queued": False}
                span.status = "error"
                self.store.set_node_status(target_id, online=False, last_error=f"HTTP {status}")
                return {
                    "ok": False,
                    "status": "failed",
                    "node_id": target_id,
                    "http_status": status,
                    "error": body.get("detail", f"worker returned HTTP {status}"),
                }
            except Exception as exc:
                # Verification Gate #2: Offline node -> explicitly queued, NEVER silently switched or claimed successful.
                span.status = "error"
                self.store.set_node_status(target_id, online=False, last_error=type(exc).__name__)
                job, _ = self.store.create_or_get_job(
                    project=project or "default",
                    node_id=target_id,
                    action="chat_read",
                    payload=payload,
                    sensitive=False,
                    state=State.QUEUED.value,
                )
                self.store.append_audit(
                    event_type="turn_queued_offline_node",
                    actor=sender,
                    project=project,
                    node_id=target_id,
                    job_id=job["job_id"],
                    details={"reason": type(exc).__name__},
                )
                return {
                    "ok": False,
                    "status": State.QUEUED.value,
                    "queued": True,
                    "job_id": job["job_id"],
                    "node_id": target_id,
                    "summary": f"Device '{target_id}' is offline. Job {job['job_id']} queued; scope will be revalidated on reconnect.",
                }

    def submit_scoped_job(
        self,
        *,
        project: str,
        node_id: str,
        action: str,
        payload: dict[str, Any],
        project_path: str | None = None,
        idempotency_key: str | None = None,
        actor: str = "operator",
        approval_ttl_seconds: int = 900,
    ) -> dict[str, Any]:
        """Submit a policy-gated scoped job to a node; queues if offline, holds if sensitive."""
        pol = self.policy.evaluate(
            PolicyRequest(action=action, project=project, device=node_id, project_path=project_path, actor=actor)
        )
        job, created = self.store.create_or_get_job(
            project=project,
            node_id=node_id,
            action=action,
            payload=payload,
            sensitive=pol.sensitive,
            state=State.QUEUED.value,
            idempotency_key=idempotency_key,
        )
        if not created:
            return {"job": job, "idempotent_replay": True, "dispatched": False}

        if pol.decision == Decision.DENY:
            job = self.store.update_job(job["job_id"], state=State.DENIED.value, error=pol.reason) or job
            self.store.append_audit(
                event_type="job_denied",
                actor=actor,
                project=project,
                node_id=node_id,
                job_id=job["job_id"],
                details={"action": action, "rule_id": pol.rule_id, "reason": pol.reason},
            )
            return {"job": job, "dispatched": False, "reason": pol.reason}

        if pol.decision == Decision.REQUIRE_APPROVAL:
            apr = self.store.create_approval(
                job_id=job["job_id"],
                action=action,
                project=project,
                device=node_id,
                payload_hash=job["payload_hash"],
                ttl_seconds=approval_ttl_seconds,
                now=self.clock(),
            )
            job = self.store.update_job(job["job_id"], state=State.APPROVAL.value, approval_id=apr["approval_id"]) or job
            self.store.append_audit(
                event_type="approval_requested",
                actor=actor,
                project=project,
                node_id=node_id,
                job_id=job["job_id"],
                details={"approval_id": apr["approval_id"], "action": action, "expires_at": apr["expires_at"]},
            )
            if self.notifier is not None:
                self.notifier.send(
                    title=f"Approval needed: {project}",
                    message=f"{action} on {node_id} (approval {apr['approval_id']})",
                    priority="high",
                    event_key=f"approval:{apr['approval_id']}",
                )
            return {"job": job, "approval": apr, "dispatched": False}

        # Low-risk allowed job -> dispatch immediately (or keep queued if device offline).
        return self.dispatch_job(job["job_id"])

    def dispatch_job(self, job_id: str) -> dict[str, Any]:
        """Revalidate policy and approval binding, then dispatch idempotently to target device."""
        job = self.store.get_job(job_id)
        if not job:
            raise KeyError(f"Unknown job_id '{job_id}'")
        if job["state"] in (State.VERIFIED.value, State.UNVERIFIED.value, State.DENIED.value, State.EXPIRED.value):
            return {"job": job, "dispatched": False, "idempotent_replay": True}

        if job["payload"].get("pmo_task_id"):
            # The delivery controller owns this job. An approval lets its next heartbeat continue; a chat turn
            # must never run in its place or mark it verified.
            return {"job": job, "dispatched": False, "reason": "resumes on the next heartbeat"}

        now = self.clock()
        pol = self.policy.evaluate(PolicyRequest(action=job["action"], project=job["project"], device=job["node_id"]))
        if pol.decision == Decision.DENY:
            job = self.store.update_job(job_id, state=State.DENIED.value, error=pol.reason) or job
            return {"job": job, "dispatched": False, "reason": pol.reason}

        approval: dict[str, Any] | None = None
        if pol.decision == Decision.REQUIRE_APPROVAL or job["sensitive"]:
            approval = self.store.get_approval(job["approval_id"]) if job["approval_id"] else None
            ok_apr, apr_reason = self.policy.validate_approval(approval, job=job, now=now)
            if not ok_apr:
                new_state = State.EXPIRED.value if "expired" in apr_reason else State.DENIED.value
                job = self.store.update_job(job_id, state=new_state, error=apr_reason) or job
                self.store.append_audit(
                    event_type="dispatch_blocked",
                    actor="hermes",
                    project=job["project"],
                    node_id=job["node_id"],
                    job_id=job_id,
                    details={"reason": apr_reason},
                )
                return {"job": job, "dispatched": False, "reason": apr_reason}

        node = self.store.get_node(job["node_id"])
        if not node:
            job = self.store.update_job(job_id, state=State.DENIED.value, error="unknown node") or job
            return {"job": job, "dispatched": False, "reason": "unknown node"}

        # Local hub execution vs remote worker execution
        if job["node_id"] == self.hub_node_id or node.get("role") == "hub":
            found, folder, reason = resolve_project_by_name(job["project"], self.policy.allowed_roots)
            if not found:
                job = self.store.update_job(job_id, state=State.DENIED.value, error=reason) or job
                return {"job": job, "dispatched": False, "reason": reason}
            if not self.store.start_job(job_id):
                return {"job": self.store.get_job(job_id) or job, "dispatched": False, "idempotent_replay": True}
            turn = self.local_router.dispatch_turn(
                message=str(job["payload"].get("message", f"Execute {job['action']} for {job['project']}")),
                project=job["project"],
                cwd=str(folder),
                explicit_agents=job["payload"].get("agents"),
                mode=str(job["payload"].get("mode", "coordinate")),
                sender="job-dispatcher",
            )
            # An agent's reply is a claim, not proof.
            final_state = State.UNVERIFIED.value if turn.get("ok") else State.FAILED.value
            job = self.store.update_job(
                job_id,
                state=final_state,
                evidence={"device": job["node_id"], "turn": turn},
                error="" if turn.get("ok") else turn.get("summary", "failed"),
            ) or job
            return {"job": job, "dispatched": True}

        # Remote worker dispatch
        if not self.store.start_job(job_id):
            return {"job": self.store.get_job(job_id) or job, "dispatched": False, "idempotent_replay": True}
        url = node["url"].rstrip("/") + "/jobs/execute"
        body = {
            "job_id": job["job_id"],
            "action": job["action"],
            "project": job["project"],
            "payload": job["payload"],
            "payload_hash": job["payload_hash"],
            "approval": approval,
        }
        try:
            status, resp = self.http_call("POST", url, body, self._auth_headers(), 120)
        except Exception as exc:
            self.store.set_node_status(job["node_id"], online=False, last_error=type(exc).__name__)
            job = self.store.update_job(job_id, state=State.QUEUED.value, error=f"device offline: {type(exc).__name__}") or job
            return {"job": job, "dispatched": False, "queued": True, "reason": "device offline"}

        if status == 200:
            self.store.set_node_status(job["node_id"], online=True)
            if resp.get("idempotent_replay") and resp.get("state") in (State.READY.value, State.RUNNING.value):
                # An earlier request for this job is still running there. The next flush collects its result.
                job = self.store.update_job(job_id, state=State.QUEUED.value, error="still running on the device") or job
                return {"job": job, "dispatched": False, "queued": True, "reason": "still running on the device"}
            # Judged from the check results themselves, so an older worker's "verified" is not taken on trust.
            checks = (resp.get("evidence") or {}).get("checks") or {}
            proven = checks.get("passed") is True and bool(checks.get("checks"))
            final_state = State.FAILED.value if not resp.get("ok") else State.VERIFIED.value if proven else State.UNVERIFIED.value
            job = self.store.update_job(
                job_id,
                state=final_state,
                evidence=resp.get("evidence", {}),
                error=str(resp.get("error", "")),
            ) or job
            self.store.append_audit(
                event_type="job_dispatched_remote",
                actor="hermes",
                project=job["project"],
                node_id=job["node_id"],
                job_id=job_id,
                details={"state": final_state, "idempotent_replay": bool(resp.get("idempotent_replay"))},
            )
            return {"job": job, "dispatched": True, "remote_response": resp}

        job = self.store.update_job(
            job_id,
            state=State.FAILED.value,
            error=str(resp.get("detail", f"worker HTTP {status}")),
        ) or job
        return {"job": job, "dispatched": False, "http_status": status}

    def flush_queued_for_node(self, node_id: str) -> dict[str, Any]:
        """When an offline worker reconnects, revalidate scope/approvals for every queued job before dispatch."""
        health = self.probe_node_health(node_id)
        if not health.get("online"):
            return {"node_id": node_id, "online": False, "flushed": 0, "results": []}
        queued = self.store.list_jobs(state=State.QUEUED.value, node_id=node_id)
        results = [self.dispatch_job(j["job_id"]) for j in queued]
        return {"node_id": node_id, "online": True, "flushed": len(results), "results": results}
