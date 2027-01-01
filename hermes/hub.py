"""Hermes Agent v2.1 FastAPI control plane hub (:8765 / Tailscale Serve :8443)."""

from __future__ import annotations

import argparse
import asyncio
import base64
import datetime as dt
import html
import json
import os
import re
import sys
import tempfile
import threading
import time
import uuid
from pathlib import Path
from typing import Any

import urllib.parse

from fastapi import Cookie, FastAPI, Header, HTTPException, Query, Request, Response
from fastapi.responses import HTMLResponse, JSONResponse, StreamingResponse
from pydantic import BaseModel, Field

from hermes import __version__
from hermes.antigravity_adapter import AntigravityAdapter
from hermes.approvals.decision import (
    DecisionError,
    approve_and_merge_task,
    discard_task_branch,
    list_pending_runs,
)
from hermes.approvals.slack import SlackNonceStore, handle_slack_interaction, verify_slack_signature
from hermes.checklist import ChecklistEngine, VALID_CHECKLIST_AGENTS, VALID_CHECKLIST_STATUSES
from hermes.control import RepoRegistry, compute_reliability_scorecard, ingest_run_telemetry
from hermes.dispatcher import NodeDispatcher
from hermes.events import EventBus
from hermes.github_readonly import GitHubReadOnlyClient
from hermes.heartbeat import HeartbeatScheduler
from hermes.kernel.ontology import OntologyStore
from hermes.mcp_hub import HermesMCPGateway, build_external_mcp_configs
from hermes.notifications import NotificationDispatcher
from hermes.ops_brief import build_brief, send_digest
from hermes.pmo import load_config, make_controller
from hermes.policy import (
    ACTION_REGISTRY,
    ActionProposal,
    Decision,
    PolicyEngine,
    PolicyRequest,
    State,
    evaluate_action,
    is_agent_or_automation_actor,
    resolve_project_by_name,
)
from hermes.providers import AgentProvider, FakeProvider, LocalModelProvider, SubscriptionCLIProvider
from hermes.readiness import run_readiness_audit
from hermes.redaction import redact_text
from hermes.router import MultiAgentRouter
from hermes.sandbox import CLAUDE_CONFINED, CODEX_CONFINED, GEMINI_PROVIDER_DOMAINS, detect_sandbox_runtime
from hermes.security import (
    PREVIEW_CSP,
    SessionManager,
    check_csrf_origin,
    compute_approval_challenge,
    extract_tailscale_identity,
    is_secure_request,
    verify_bearer_token,
)
from hermes.storage import HermesStore
from hermes.telemetry import HermesTracer
from hermes.voice import VoicePipeline, select_default_voice_backend
from hermes.worktree import WorktreeManager, run_trusted_checks

STATIC_DIR = Path(__file__).resolve().parent / "static"
CONFIG_DIR = Path(__file__).resolve().parent.parent / "config"


class UnlockRequest(BaseModel):
    token: str = Field(..., min_length=1)
    actor: str = "operator"


class ChatSendRequest(BaseModel):
    message: str = Field(..., min_length=1, max_length=8000)
    project: str = ""
    node_id: str | None = None
    agents: list[str] | None = None
    mode: str = "coordinate"
    timeout: int = Field(default=120, ge=5, le=600)


class VoiceChatRequest(BaseModel):
    audio_b64: str = Field(..., min_length=1)
    content_type: str = "audio/webm"
    suffix: str = ".webm"
    project: str = ""
    node_id: str | None = None
    agents: list[str] | None = None
    mode: str = "coordinate"
    timeout: int = Field(default=120, ge=5, le=600)


class NotifyRequest(BaseModel):
    message: str = Field(..., min_length=1, max_length=2000)
    title: str = "Hermes PMO"
    priority: str = "default"
    imessage_to: str | None = None
    event_key: str | None = None


class ChecklistCreateRequest(BaseModel):
    title: str | None = None
    items: list[dict[str, Any]] | None = None
    agent: str = "auto"
    node_id: str = "mac-studio"


class ChecklistPatchRequest(BaseModel):
    title: str | None = None
    status: str | None = None
    agent: str | None = None
    node_id: str | None = None


class ChecklistRunRequest(BaseModel):
    timeout: int = Field(default=120, ge=5, le=600)
    use_worktree: bool = True
    item_ids: list[str] | None = None
    max_workers: int = Field(default=3, ge=1, le=5)


class JobSubmitRequest(BaseModel):
    project: str = Field(..., min_length=1)
    node_id: str = "mac-studio"
    action: str = Field(..., min_length=1)
    payload: dict[str, Any] = Field(default_factory=dict)
    idempotency_key: str | None = None
    approval_ttl_seconds: int = Field(default=900, ge=30, le=86400)


class ApprovalDecisionRequest(BaseModel):
    actor: str = "operator"
    reason: str = ""


class PolicyEvalRequest(BaseModel):
    action: str
    project: str
    device: str = "mac-studio"
    project_path: str | None = None


class HeartbeatEnableRequest(BaseModel):
    enabled: bool


class ActionEvaluateRequest(BaseModel):
    action_type: str = Field(..., min_length=1, max_length=100)
    target_id: str = Field(..., min_length=1, max_length=200)
    params: dict[str, Any] = Field(default_factory=dict)


class RepoRegisterRequest(BaseModel):
    name: str = Field(..., min_length=1, max_length=80)
    local_path: str = Field(default="", max_length=500)
    remote_url: str = Field(default="", max_length=300)
    default_branch: str = Field(default="main", min_length=1, max_length=120)


class RunIngestRequest(BaseModel):
    task_id: str = Field(..., min_length=1, max_length=100)
    repo: str = Field(..., min_length=1, max_length=80)
    status: str = Field(default="", max_length=40)
    outcome: str = Field(default="", max_length=40)
    base_branch: str = Field(default="main", max_length=120)
    base_commit: str = Field(default="unknown", max_length=64)
    branch: str = Field(default="", max_length=120)
    agent: str = Field(default="exec", max_length=40)
    title: str = Field(default="", max_length=200)
    commit_sha: str = Field(default="", max_length=64)
    verified_commit: str = Field(default="", max_length=64)
    attempts: int = Field(default=1, ge=1, le=100)
    secret_findings: int = Field(default=0, ge=0, le=10000)
    agent_exit: int | None = Field(default=None, ge=-255, le=255)
    sandbox_backend: str = Field(default="ci", max_length=40)
    problems: list[str] = Field(default_factory=list, max_length=20)
    changed_files: list[str] = Field(default_factory=list, max_length=200)
    started_at: str = Field(default="", max_length=64)
    source: str = Field(default="ci-ingest", max_length=60)


def create_hub_app(
    *,
    store: HermesStore | None = None,
    allowed_roots: list[str | Path] | None = None,
    providers: dict[str, AgentProvider] | None = None,
    operator_token: str | None = None,
    ingest_token: str | None = None,
    node_auth_token: str | None = None,
    allowed_origins: list[str] | None = None,
    allow_unauthenticated: bool = False,
    hub_node_id: str = "mac-studio",
    nodes_config: list[dict[str, Any]] | None = None,
    notifier: NotificationDispatcher | None = None,
    voice_pipeline: VoicePipeline | None = None,
    github_client: GitHubReadOnlyClient | None = None,
    project_checks: dict[str, list[list[str]]] | None = None,
    worktree_root: Path | None = None,
    heartbeat_scheduler_enabled: bool | None = None,
    dispatcher_http_call: Any = None,
    pmo_config: dict[str, Any] | None = None,
    pmo_tracker: Any = None,
    clock: Any = None,
    ontology_path: Path | str | None = None,
    ledger_path: Path | str | None = None,
    repo_path: Path | str | None = None,
    expose_openapi_docs: bool | None = None,
) -> FastAPI:
    hub_store = store or HermesStore(":memory:")
    hub_store.recover_on_startup()
    tracer = HermesTracer(hub_store)
    events = EventBus()

    roots = [Path(r) for r in (allowed_roots or [Path.cwd()])]
    op_token = (operator_token if operator_token is not None else os.environ.get("HERMES_ACCESS_TOKEN", "")).strip()
    ing_token = (ingest_token if ingest_token is not None else os.environ.get("HERMES_INGEST_TOKEN", "")).strip()
    n_token = (node_auth_token if node_auth_token is not None else os.environ.get("NODE_AUTH_TOKEN", "")).strip()
    origins = allowed_origins or ["http://127.0.0.1:8765", "http://localhost:8765"]
    sessions = SessionManager(access_token=op_token)
    expose_docs = (
        bool(expose_openapi_docs)
        if expose_openapi_docs is not None
        else os.environ.get("HERMES_EXPOSE_DOCS", "0").strip() == "1"
    )
    unlock_lock = threading.Lock()
    unlock_failures: dict[str, list[float]] = {}

    # Load nodes into persistent store
    initial_nodes = nodes_config
    if initial_nodes is None:
        example_path = CONFIG_DIR / "nodes.example.json"
        if example_path.is_file():
            initial_nodes = json.loads(example_path.read_text(encoding="utf-8")).get("nodes", [])
        else:
            initial_nodes = [
                {"node_id": hub_node_id, "role": "hub", "platform": "macos", "url": "http://127.0.0.1:8765", "online": True}
            ]
    for n in initial_nodes:
        node_copy = dict(n)
        if node_copy.get("node_id") == hub_node_id:
            node_copy["online"] = True
        hub_store.upsert_node(node_copy)

    authorized_devices = {n["node_id"] for n in hub_store.list_nodes()}
    policy = PolicyEngine(allowed_roots=roots, authorized_devices=authorized_devices)

    wt_dir = worktree_root or (
        Path(hub_store.db_path).parent / "worktrees"
        if str(hub_store.db_path) != ":memory:"
        else Path(tempfile.mkdtemp(prefix="hermes-worktrees-"))
    )
    worktrees = WorktreeManager(store=hub_store, worktree_root=wt_dir)
    mcp_gateway = HermesMCPGateway(
        store=hub_store,
        policy=policy,
        allowed_roots=roots,
        device_id=hub_node_id,
        worktrees=worktrees,
        project_checks=project_checks,
        github_client=github_client,
    )

    hub_providers = providers or {
        "claude": SubscriptionCLIProvider(name="claude", binary="claude", base_args=["-p", *CLAUDE_CONFINED]),
        "codex": SubscriptionCLIProvider(name="codex", binary="codex", base_args=["exec", *CODEX_CONFINED]),
        "gemini": SubscriptionCLIProvider(
            name="gemini",
            binary="gemini",
            base_args=["-p"],
            sandbox_domains=GEMINI_PROVIDER_DOMAINS,
        ),
        "local": LocalModelProvider(mcp_gateway=mcp_gateway),
        "antigravity": AntigravityAdapter(policy_engine=policy, device_id=hub_node_id, live_enabled=False),
    }

    router = MultiAgentRouter(providers=hub_providers, store=hub_store, tracer=tracer, node_id=hub_node_id)
    notif = notifier or NotificationDispatcher(store=hub_store)
    dispatcher = NodeDispatcher(
        hub_node_id=hub_node_id,
        store=hub_store,
        policy=policy,
        local_router=router,
        node_auth_token=n_token,
        notifier=notif,
        tracer=tracer,
        http_call=dispatcher_http_call,
        clock=clock,
    )

    checklists = ChecklistEngine(store=hub_store, router=router, worktrees=worktrees, project_checks=project_checks)
    voice = voice_pipeline or VoicePipeline(select_default_voice_backend())

    hb_enabled = (
        heartbeat_scheduler_enabled
        if heartbeat_scheduler_enabled is not None
        else os.environ.get("HERMES_HEARTBEAT_SCHEDULER_ENABLED", "0") == "1"
    )
    worker_prov = hub_providers.get("codex") or next(iter(hub_providers.values()))
    reviewer_prov = next((p for name, p in hub_providers.items() if name != worker_prov.name), FakeProvider("reviewer"))

    def _notify(key: str, payload: dict[str, Any]) -> bool:
        # The heartbeat has already recorded its own keys, so the channel uses a separate one. Sharing it made every
        # heartbeat alert look like a repeat, and none was ever sent.
        sent = notif.send(
            title=str(payload.get("title") or "Hermes needs you"), message=str(payload.get("message", "")),
            priority=str(payload.get("priority", "default")), event_key=f"sent:{key}",
        )
        return bool(sent.get("ok")) and not sent.get("deduplicated")

    def _checks_for(repo: Path) -> tuple[bool, str]:
        ran = run_trusted_checks(repo, (project_checks or {}).get(repo.name, []))
        return bool(ran["passed"]), str(ran.get("reason") or f"{ran.get('passed_count', 0)} of {ran.get('total_count', 0)} checks passed")

    pmo = (
        make_controller(
            pmo_config, store=hub_store, policy=policy, worktrees=worktrees, evidence_root=wt_dir.parent / "evidence", tracker=pmo_tracker,
            agents=providers, notify_fn=_notify, clock=clock,
        )
        if pmo_config
        else None
    )
    heartbeat = HeartbeatScheduler(
        store=hub_store,
        policy=policy,
        worker_provider=worker_prov,
        reviewer_provider=reviewer_prov,
        scheduler_enabled=hb_enabled,
        clock=clock,
        notify_fn=_notify,
        check_fn=_checks_for if project_checks else None,
        delivery=pmo,
        digest_fn=(lambda: send_digest(pmo)) if pmo else None,
    )

    app = FastAPI(
        title="Hermes Agent PMO Hub",
        version=__version__,
        docs_url="/docs" if expose_docs else None,
        redoc_url="/redoc" if expose_docs else None,
        openapi_url="/openapi.json" if expose_docs else None,
    )
    app.state.store = hub_store
    app.state.policy = policy
    app.state.router = router
    app.state.dispatcher = dispatcher
    app.state.worktrees = worktrees
    app.state.mcp_gateway = mcp_gateway
    app.state.checklists = checklists
    app.state.heartbeat = heartbeat
    app.state.pmo = pmo
    app.state.notifier = notif
    app.state.voice = voice
    app.state.github_client = github_client
    app.state.events = events
    app.state.tracer = tracer

    def _authenticate(
        request: Request,
        authorization: str | None,
        hermes_session: str | None,
        *,
        state_changing: bool = False,
    ) -> str:
        """Verify HttpOnly session cookie or Bearer token, plus CSRF Origin on writes."""
        if not op_token:
            if not allow_unauthenticated:
                raise HTTPException(
                    status_code=503,
                    detail="HERMES_ACCESS_TOKEN not configured (fail-closed)",
                )
            if state_changing and request.headers.get("origin"):
                ok_csrf, csrf_reason = check_csrf_origin(
                    method=request.method,
                    origin_header=request.headers.get("origin"),
                    allowed_origins=origins,
                    has_bearer_auth=False,
                )
                if not ok_csrf:
                    raise HTTPException(status_code=403, detail=csrf_reason)
            return "operator"
        has_bearer = bool(authorization and authorization.lower().startswith("bearer "))
        actor = ""
        if has_bearer:
            ok, status, reason = verify_bearer_token(authorization, op_token)
            if not ok:
                raise HTTPException(status_code=status, detail=reason)
            actor = "bearer-operator"
        elif hermes_session:
            verified = sessions.verify_cookie(hermes_session)
            if not verified:
                raise HTTPException(status_code=401, detail="invalid or expired session cookie")
            actor = verified["actor"]
        else:
            raise HTTPException(status_code=401, detail="authentication required")

        if state_changing:
            ok_csrf, csrf_reason = check_csrf_origin(
                method=request.method,
                origin_header=request.headers.get("origin"),
                allowed_origins=origins,
                has_bearer_auth=has_bearer,
            )
            if not ok_csrf:
                raise HTTPException(status_code=403, detail=csrf_reason)
        return actor

    def _authenticate_ingest(
        request: Request,
        authorization: str | None,
        hermes_session: str | None,
    ) -> str:
        """Accept least-privilege HERMES_INGEST_TOKEN (strictly scoped to /api/ingest/run) or operator auth."""
        if ing_token and authorization and authorization.lower().startswith("bearer "):
            ok, _, _ = verify_bearer_token(authorization, ing_token)
            if ok:
                return "ci-ingest"
        return _authenticate(request, authorization, hermes_session, state_changing=True)

    def _discover_projects() -> list[str]:
        found: set[str] = set()
        for root in roots:
            resolved = Path(os.path.expanduser(str(root))).resolve(strict=False)
            if resolved.is_dir():
                for child in resolved.iterdir():
                    if child.is_dir() and not child.name.startswith("."):
                        found.add(child.name)
        return sorted(found)

    def _resolve_project_or_403(project_name: str) -> Path:
        ok, path, reason = resolve_project_by_name(project_name, roots)
        if not ok or path is None:
            status = 403 if ("invalid" in reason or "outside" in reason or "traversal" in reason) else 404
            raise HTTPException(status_code=status, detail=reason)
        return path

    # ---- PWA & Static Routes ----

    _HTML_SECURITY_HEADERS = {
        "Cache-Control": "no-store",
        "X-Content-Type-Options": "nosniff",
        "X-Frame-Options": "DENY",
        "Referrer-Policy": "no-referrer",
        "Content-Security-Policy": (
            "default-src 'self'; script-src 'self' 'unsafe-inline'; style-src 'self' 'unsafe-inline'; "
            "img-src 'self' data:; connect-src 'self'; base-uri 'none'; frame-ancestors 'none'; "
            "form-action 'self'; object-src 'none'"
        ),
    }

    @app.get("/", response_class=HTMLResponse)
    @app.get("/chat", response_class=HTMLResponse)
    def serve_pwa() -> Response:
        html_path = STATIC_DIR / "index.html"
        content = html_path.read_text(encoding="utf-8") if html_path.is_file() else "<h1>Hermes PMO</h1>"
        return HTMLResponse(content=content, headers=_HTML_SECURITY_HEADERS)

    @app.get("/ops", response_class=HTMLResponse)
    def serve_ops() -> Response:
        return HTMLResponse(
            content=(STATIC_DIR / "ops.html").read_text(encoding="utf-8"),
            headers=_HTML_SECURITY_HEADERS,
        )

    @app.get("/pmo/brief")
    def pmo_brief(request: Request, authorization: str | None = Header(default=None), hermes_session: str | None = Cookie(default=None)) -> dict[str, Any]:
        _authenticate(request, authorization, hermes_session)
        if pmo is None:
            raise HTTPException(status_code=503, detail="Asana is not set up for this hub yet")
        return build_brief(pmo)

    @app.post("/pmo/tasks/{task_id}/{command}")
    def pmo_command(
        task_id: str, command: str, request: Request, authorization: str | None = Header(default=None), hermes_session: str | None = Cookie(default=None)
    ) -> dict[str, Any]:
        actor = _authenticate(request, authorization, hermes_session, state_changing=True)
        if pmo is None or command not in ("cancel", "retry"):
            raise HTTPException(status_code=404, detail="not found")
        done = (pmo.cancel if command == "cancel" else pmo.retry)(task_id, actor=actor)
        if done is None:
            raise HTTPException(status_code=404, detail="unknown task")
        return {"task_id": task_id, "state": done["state"], "cancel_requested": bool(done["cancel_requested"])}

    @app.get("/manifest.webmanifest")
    def serve_manifest() -> Response:
        manifest = {
            "name": "Hermes · Agent PMO",
            "short_name": "Hermes",
            "start_url": "/chat",
            "display": "standalone",
            "background_color": "#0b1727",
            "theme_color": "#0b1727",
        }
        return JSONResponse(content=manifest, media_type="application/manifest+json")

    @app.get("/preview/{artifact_name}")
    def serve_sandboxed_preview(
        artifact_name: str,
        request: Request,
        authorization: str | None = Header(default=None),
        hermes_session: str | None = Cookie(default=None),
    ) -> Response:
        _authenticate(request, authorization, hermes_session)
        if ".." in artifact_name or "/" in artifact_name or "\\" in artifact_name:
            raise HTTPException(status_code=403, detail="invalid preview artifact name")
        safe = html.escape(redact_text(artifact_name), quote=True)
        body = f"<!doctype html><html><body><pre>Sandboxed preview placeholder: {safe}</pre></body></html>"
        return HTMLResponse(
            content=body,
            headers={
                "Content-Security-Policy": PREVIEW_CSP,
                "Cache-Control": "no-store",
                "X-Content-Type-Options": "nosniff",
            },
        )

    @app.post("/auth/unlock")
    def auth_unlock(req: UnlockRequest, request: Request, response: Response) -> dict[str, Any]:
        if not op_token:
            if not allow_unauthenticated:
                raise HTTPException(status_code=503, detail="HERMES_ACCESS_TOKEN not configured (fail-closed)")
            return {"ok": True, "auth_enabled": False}
        client_host = request.client.host if request.client else "unknown"
        now_mono = time.monotonic()
        with unlock_lock:
            recent = [t for t in unlock_failures.get(client_host, []) if now_mono - t < 60.0]
            if recent:
                unlock_failures[client_host] = recent
            else:
                unlock_failures.pop(client_host, None)
            if len(recent) >= 10:
                raise HTTPException(
                    status_code=429,
                    detail="too many failed unlock attempts; try again in 60 seconds",
                    headers={"Retry-After": "60"},
                )
        ts_login = extract_tailscale_identity(request.headers, client_host)
        effective_actor = (ts_login or req.actor).strip()
        if not effective_actor or is_agent_or_automation_actor(effective_actor):
            raise HTTPException(status_code=403, detail="model/agent actor cannot unlock operator session")
        cookie_val = sessions.unlock(req.token, actor=effective_actor)
        if not cookie_val:
            with unlock_lock:
                if len(unlock_failures) >= 4096:
                    stale = [k for k, ts in unlock_failures.items() if not ts or now_mono - ts[-1] >= 60.0]
                    for k in stale:
                        unlock_failures.pop(k, None)
                    if len(unlock_failures) >= 4096:
                        oldest_key = min(unlock_failures, key=lambda k: unlock_failures[k][-1])
                        unlock_failures.pop(oldest_key, None)
                unlock_failures.setdefault(client_host, []).append(now_mono)
            raise HTTPException(status_code=401, detail="invalid access token")
        with unlock_lock:
            unlock_failures.pop(client_host, None)
        secure_cookie = is_secure_request(
            scheme=request.url.scheme,
            forwarded_proto=request.headers.get("x-forwarded-proto"),
            force_secure_env=os.environ.get("HERMES_COOKIE_SECURE"),
        )
        response.set_cookie(
            key=SessionManager.COOKIE_NAME,
            value=cookie_val,
            httponly=True,
            samesite="strict",
            secure=secure_cookie,
        )
        return {"ok": True, "actor": effective_actor, "secure_cookie": secure_cookie}

    # ---- Health, Readiness & Instructions ----

    @app.get("/hermes/instructions")
    def get_instructions(
        request: Request,
        authorization: str | None = Header(default=None),
        hermes_session: str | None = Cookie(default=None),
    ) -> dict[str, str]:
        _authenticate(request, authorization, hermes_session)
        inst_path = CONFIG_DIR / "hermes_instructions.md"
        text = inst_path.read_text(encoding="utf-8") if inst_path.is_file() else "Hermes control plane instructions."
        return {"instructions": text}

    @app.get("/hermes/readiness")
    def get_readiness(
        request: Request,
        authorization: str | None = Header(default=None),
        hermes_session: str | None = Cookie(default=None),
    ) -> dict[str, Any]:
        _authenticate(request, authorization, hermes_session)
        return run_readiness_audit(
            store=hub_store,
            policy=policy,
            allowed_roots=roots,
            operator_token_configured=bool(op_token),
            node_auth_configured=bool(n_token),
            ntfy_configured=bool(notif.ntfy_topic_url),
            voice_available=voice.backend.available(),
            heartbeat_scheduler_enabled=heartbeat.scheduler_enabled,
            github_readonly_configured=github_client is not None,
            registered_agents=set(hub_providers.keys()),
        )

    @app.get("/chat/health")
    def chat_health(
        request: Request,
        authorization: str | None = Header(default=None),
        hermes_session: str | None = Cookie(default=None),
    ) -> dict[str, Any]:
        if op_token:
            try:
                _authenticate(request, authorization, hermes_session)
            except HTTPException:
                return {"ok": True, "version": __version__, "auth_required": True}
        elif not allow_unauthenticated:
            return {"ok": True, "version": __version__, "auth_required": True}
        return {
            "ok": True,
            "version": __version__,
            "node_id": hub_node_id,
            "agents": {name: prov.health() for name, prov in hub_providers.items()},
            "allowed_project_roots": [redact_text(str(r)) for r in roots],
            "projects": _discover_projects(),
            "nodes": hub_store.list_nodes(),
            "history_count": hub_store.count_messages(),
            "node_auth_configured": bool(n_token),
            "ntfy_configured": bool(notif.ntfy_topic_url),
            "voice_backend": voice.backend.name,
            "sandbox": detect_sandbox_runtime(),
            "mcp_tools": [t["function"]["name"] for t in mcp_gateway.list_tools()],
        }

    # ---- Chat, Voice, Search, SSE & Notifications ----

    @app.get("/chat/history")
    def get_history(
        request: Request,
        limit: int = Query(default=100, ge=1, le=500),
        project: str | None = None,
        authorization: str | None = Header(default=None),
        hermes_session: str | None = Cookie(default=None),
    ) -> dict[str, Any]:
        _authenticate(request, authorization, hermes_session)
        return {"messages": hub_store.get_history(limit=limit, project=project)}

    @app.delete("/chat/history")
    def delete_history(
        request: Request,
        authorization: str | None = Header(default=None),
        hermes_session: str | None = Cookie(default=None),
    ) -> dict[str, Any]:
        actor = _authenticate(request, authorization, hermes_session, state_changing=True)
        deleted = hub_store.clear_history()
        hub_store.append_audit(event_type="history_cleared", actor=actor, details={"deleted": deleted})
        return {"ok": True, "deleted": deleted}

    @app.get("/chat/search")
    def search_memory(
        request: Request,
        q: str = Query(..., min_length=1, max_length=200),
        scope: str = Query(default="all"),
        project: str | None = None,
        limit: int = Query(default=20, ge=1, le=100),
        authorization: str | None = Header(default=None),
        hermes_session: str | None = Cookie(default=None),
    ) -> dict[str, Any]:
        _authenticate(request, authorization, hermes_session)
        if scope not in ("all", "messages", "checklists"):
            raise HTTPException(status_code=400, detail="scope must be all, messages, or checklists")
        return {"query": q, "results": hub_store.search(q, scope=scope, project=project, limit=limit)}

    @app.get("/chat/events")
    def stream_events(
        request: Request,
        max_events: int | None = Query(default=None, ge=1, le=50),
        last_event_id: str | None = Header(default=None, alias="Last-Event-ID"),
        authorization: str | None = Header(default=None),
        hermes_session: str | None = Cookie(default=None),
    ) -> StreamingResponse:
        _authenticate(request, authorization, hermes_session)
        return StreamingResponse(
            events.subscribe(max_events=max_events, timeout=1.0, last_event_id=last_event_id),
            media_type="text/event-stream",
        )

    @app.post("/chat/send")
    def chat_send(
        req: ChatSendRequest,
        request: Request,
        authorization: str | None = Header(default=None),
        hermes_session: str | None = Cookie(default=None),
    ) -> dict[str, Any]:
        actor = _authenticate(request, authorization, hermes_session, state_changing=True)
        cwd = str(roots[0])
        if req.project and (not req.node_id or req.node_id == hub_node_id):
            proj_path = _resolve_project_or_403(req.project)
            cwd = str(proj_path)
        try:
            result = dispatcher.forward_chat_turn(
                node_id=req.node_id,
                message=req.message,
                project=req.project,
                cwd=cwd,
                explicit_agents=req.agents,
                mode=req.mode,
                timeout=req.timeout,
                sender=actor,
            )
        except KeyError as exc:
            raise HTTPException(status_code=404, detail=str(exc)) from exc
        except PermissionError as exc:
            raise HTTPException(status_code=403, detail=str(exc)) from exc
        except ValueError as exc:
            raise HTTPException(status_code=400, detail=str(exc)) from exc
        events.publish("chat_turn", {"node_id": result.get("node_id"), "project": req.project, "status": result.get("status")})
        return result

    @app.post("/chat/voice")
    def chat_voice(
        req: VoiceChatRequest,
        request: Request,
        authorization: str | None = Header(default=None),
        hermes_session: str | None = Cookie(default=None),
    ) -> dict[str, Any]:
        actor = _authenticate(request, authorization, hermes_session, state_changing=True)
        try:
            raw_audio = base64.b64decode(req.audio_b64, validate=True)
            stt = voice.transcribe_and_discard(raw_audio, content_type=req.content_type, suffix=req.suffix)
        except Exception as exc:
            raise HTTPException(status_code=400, detail=f"invalid voice payload: {exc}") from exc
        if not stt["ok"] or not stt["transcript"]:
            raise HTTPException(status_code=503, detail=stt.get("error") or "local transcription failed")

        cwd = str(roots[0])
        if req.project and (not req.node_id or req.node_id == hub_node_id):
            cwd = str(_resolve_project_or_403(req.project))

        # Voice is an input, NOT a new authority — route through exact same policy/dispatch path.
        turn = dispatcher.forward_chat_turn(
            node_id=req.node_id,
            message=stt["transcript"],
            project=req.project,
            cwd=cwd,
            explicit_agents=req.agents,
            mode=req.mode,
            timeout=req.timeout,
            sender=f"voice:{actor}",
        )
        return {"voice": stt, "turn": turn}

    @app.post("/chat/notify")
    def chat_notify(
        req: NotifyRequest,
        request: Request,
        authorization: str | None = Header(default=None),
        hermes_session: str | None = Cookie(default=None),
    ) -> dict[str, Any]:
        _authenticate(request, authorization, hermes_session, state_changing=True)
        return notif.send(
            message=req.message,
            title=req.title,
            priority=req.priority,
            imessage_to=req.imessage_to,
            event_key=req.event_key,
        )

    # ---- Nodes & Offline Queue ----

    @app.get("/nodes")
    def list_nodes(
        request: Request,
        authorization: str | None = Header(default=None),
        hermes_session: str | None = Cookie(default=None),
    ) -> dict[str, Any]:
        _authenticate(request, authorization, hermes_session)
        return {"nodes": hub_store.list_nodes()}

    @app.get("/nodes/{node_id}/health")
    def node_health(
        node_id: str,
        request: Request,
        authorization: str | None = Header(default=None),
        hermes_session: str | None = Cookie(default=None),
    ) -> dict[str, Any]:
        _authenticate(request, authorization, hermes_session)
        try:
            return dispatcher.probe_node_health(node_id)
        except KeyError as exc:
            raise HTTPException(status_code=404, detail=str(exc)) from exc

    @app.post("/nodes/{node_id}/flush")
    def flush_node_queue(
        node_id: str,
        request: Request,
        authorization: str | None = Header(default=None),
        hermes_session: str | None = Cookie(default=None),
    ) -> dict[str, Any]:
        _authenticate(request, authorization, hermes_session, state_changing=True)
        try:
            return dispatcher.flush_queued_for_node(node_id)
        except KeyError as exc:
            raise HTTPException(status_code=404, detail=str(exc)) from exc

    # ---- Policy, Jobs & Human Approvals ----

    @app.post("/policy/evaluate")
    def evaluate_policy(
        req: PolicyEvalRequest,
        request: Request,
        authorization: str | None = Header(default=None),
        hermes_session: str | None = Cookie(default=None),
    ) -> dict[str, Any]:
        _authenticate(request, authorization, hermes_session, state_changing=True)
        res = policy.evaluate(
            PolicyRequest(action=req.action, project=req.project, device=req.device, project_path=req.project_path)
        )
        return {"decision": res.decision.value, "rule_id": res.rule_id, "reason": res.reason, "sensitive": res.sensitive}

    @app.post("/jobs/submit")
    def submit_job(
        req: JobSubmitRequest,
        request: Request,
        authorization: str | None = Header(default=None),
        hermes_session: str | None = Cookie(default=None),
    ) -> dict[str, Any]:
        actor = _authenticate(request, authorization, hermes_session, state_changing=True)
        res = dispatcher.submit_scoped_job(
            project=req.project,
            node_id=req.node_id,
            action=req.action,
            payload=req.payload,
            idempotency_key=req.idempotency_key,
            actor=actor,
            approval_ttl_seconds=req.approval_ttl_seconds,
        )
        events.publish("job_updated", {"job_id": res["job"]["job_id"], "state": res["job"]["state"]})
        return res

    @app.get("/jobs")
    def list_jobs(
        request: Request,
        state: str | None = None,
        node_id: str | None = None,
        project: str | None = None,
        authorization: str | None = Header(default=None),
        hermes_session: str | None = Cookie(default=None),
    ) -> dict[str, Any]:
        # Job records carry submitted payloads and execution evidence (agent transcripts),
        # so they get the same read authentication as /chat/history.
        _authenticate(request, authorization, hermes_session)
        return {"jobs": hub_store.list_jobs(state=state, node_id=node_id, project=project)}

    @app.get("/approvals")
    def list_approvals(
        request: Request,
        decision: str | None = None,
        authorization: str | None = Header(default=None),
        hermes_session: str | None = Cookie(default=None),
    ) -> dict[str, Any]:
        _authenticate(request, authorization, hermes_session)
        return {"approvals": hub_store.list_approvals(decision=decision)}

    @app.get("/approvals/{approval_id}/challenge")
    def get_approval_challenge(
        approval_id: str,
        request: Request,
        authorization: str | None = Header(default=None),
        hermes_session: str | None = Cookie(default=None),
    ) -> dict[str, Any]:
        _authenticate(request, authorization, hermes_session)
        apr = hub_store.get_approval(approval_id)
        if not apr:
            raise HTTPException(status_code=404, detail="approval not found")
        challenge = compute_approval_challenge(
            approval_id=apr["approval_id"],
            job_id=apr["job_id"],
            action=apr["action"],
            project=apr["project"],
            device=apr["device"],
            payload_hash=apr["payload_hash"],
            expires_at=apr["expires_at"],
        )
        return {"approval_id": approval_id, "challenge": challenge, "expires_at": apr["expires_at"]}

    @app.post("/approvals/{approval_id}/approve")
    def approve_request(
        approval_id: str,
        req: ApprovalDecisionRequest,
        request: Request,
        authorization: str | None = Header(default=None),
        hermes_session: str | None = Cookie(default=None),
    ) -> dict[str, Any]:
        auth_actor = _authenticate(request, authorization, hermes_session, state_changing=True)
        req_actor = req.actor.strip()
        if not req_actor or is_agent_or_automation_actor(req_actor) or is_agent_or_automation_actor(auth_actor):
            raise HTTPException(status_code=403, detail="model/agent actor cannot authorize approval")
        # Prevent actor spoofing: bind to authenticated identity whenever auth is enabled (Bearer or session cookie).
        effective_actor = auth_actor if op_token else req_actor
        now = clock() if clock else dt.datetime.now(dt.timezone.utc)
        apr = hub_store.decide_approval(approval_id, decision="approved", actor=effective_actor, reason=req.reason, now=now)
        if not apr:
            raise HTTPException(status_code=404, detail="approval not found")
        hub_store.append_audit(
            event_type="approval_decided",
            actor=effective_actor,
            project=apr["project"],
            node_id=apr["device"],
            job_id=apr["job_id"],
            details={"approval_id": approval_id, "decision": apr["decision"], "reason": req.reason},
        )
        if apr["decision"] == "expired":
            hub_store.update_job(apr["job_id"], state=State.EXPIRED.value, error="approval expired")
            return {"approval": apr, "dispatched": False, "reason": "approval expired"}
        dispatch_res = dispatcher.dispatch_job(apr["job_id"])
        events.publish("approval_approved", {"approval_id": approval_id, "job_id": apr["job_id"]})
        return {"approval": apr, **dispatch_res}

    @app.post("/approvals/{approval_id}/deny")
    def deny_request(
        approval_id: str,
        req: ApprovalDecisionRequest,
        request: Request,
        authorization: str | None = Header(default=None),
        hermes_session: str | None = Cookie(default=None),
    ) -> dict[str, Any]:
        auth_actor = _authenticate(request, authorization, hermes_session, state_changing=True)
        req_actor = req.actor.strip()
        if not req_actor or is_agent_or_automation_actor(req_actor) or is_agent_or_automation_actor(auth_actor):
            raise HTTPException(status_code=403, detail="model/agent actor cannot authorize approval")
        effective_actor = auth_actor if op_token else req_actor
        apr = hub_store.decide_approval(approval_id, decision="denied", actor=effective_actor, reason=req.reason)
        if not apr:
            raise HTTPException(status_code=404, detail="approval not found")
        hub_store.update_job(apr["job_id"], state=State.DENIED.value, error=req.reason or "denied by operator")
        hub_store.append_audit(
            event_type="approval_denied",
            actor=effective_actor,
            project=apr["project"],
            node_id=apr["device"],
            job_id=apr["job_id"],
            details={"approval_id": approval_id, "reason": req.reason},
        )
        events.publish("approval_denied", {"approval_id": approval_id, "job_id": apr["job_id"]})
        return {"approval": apr, "dispatched": False}

    # ---- Per-Project Checklists & Worktrees ----

    @app.get("/projects/{project_name}/checklist")
    def get_checklist(
        project_name: str,
        request: Request,
        authorization: str | None = Header(default=None),
        hermes_session: str | None = Cookie(default=None),
    ) -> dict[str, Any]:
        _authenticate(request, authorization, hermes_session)
        proj_path = _resolve_project_or_403(project_name)
        return checklists.get_summary(project_name, repo_path=proj_path)

    @app.post("/projects/{project_name}/checklist")
    def add_checklist(
        project_name: str,
        req: ChecklistCreateRequest,
        request: Request,
        authorization: str | None = Header(default=None),
        hermes_session: str | None = Cookie(default=None),
    ) -> dict[str, Any]:
        _authenticate(request, authorization, hermes_session, state_changing=True)
        _resolve_project_or_403(project_name)
        try:
            created = checklists.add_items(
                project_name,
                title=req.title,
                items=req.items,
                agent=req.agent,
                node_id=req.node_id,
            )
        except ValueError as exc:
            raise HTTPException(status_code=400, detail=str(exc)) from exc
        return {"items": created}

    @app.patch("/projects/{project_name}/checklist/{item_id}")
    def patch_checklist(
        project_name: str,
        item_id: str,
        req: ChecklistPatchRequest,
        request: Request,
        authorization: str | None = Header(default=None),
        hermes_session: str | None = Cookie(default=None),
    ) -> dict[str, Any]:
        _authenticate(request, authorization, hermes_session, state_changing=True)
        _resolve_project_or_403(project_name)
        if req.agent is not None and req.agent not in VALID_CHECKLIST_AGENTS:
            raise HTTPException(status_code=400, detail="invalid agent")
        if req.status is not None and req.status not in VALID_CHECKLIST_STATUSES:
            raise HTTPException(status_code=400, detail="invalid status")
        updated = hub_store.update_checklist_item(
            project_name,
            item_id,
            title=req.title,
            status=req.status,
            agent=req.agent,
            node_id=req.node_id,
        )
        if not updated:
            raise HTTPException(status_code=404, detail="checklist item not found")
        return {"item": updated}

    @app.delete("/projects/{project_name}/checklist/{item_id}")
    def delete_checklist(
        project_name: str,
        item_id: str,
        request: Request,
        authorization: str | None = Header(default=None),
        hermes_session: str | None = Cookie(default=None),
    ) -> dict[str, Any]:
        _authenticate(request, authorization, hermes_session, state_changing=True)
        _resolve_project_or_403(project_name)
        if not hub_store.delete_checklist_item(project_name, item_id):
            raise HTTPException(status_code=404, detail="checklist item not found")
        return {"ok": True}

    @app.post("/projects/{project_name}/checklist/run-next")
    def run_next_checklist(
        project_name: str,
        req: ChecklistRunRequest,
        request: Request,
        authorization: str | None = Header(default=None),
        hermes_session: str | None = Cookie(default=None),
    ) -> dict[str, Any]:
        _authenticate(request, authorization, hermes_session, state_changing=True)
        proj_path = _resolve_project_or_403(project_name)
        res = checklists.run_next(project_name, repo_path=proj_path, timeout=req.timeout, use_worktree=req.use_worktree)
        if res is None:
            return {"ran": False, "message": "no pending checklist items"}
        return {"ran": True, **res}

    @app.post("/projects/{project_name}/checklist/{item_id}/run")
    def run_one_checklist(
        project_name: str,
        item_id: str,
        req: ChecklistRunRequest,
        request: Request,
        authorization: str | None = Header(default=None),
        hermes_session: str | None = Cookie(default=None),
    ) -> dict[str, Any]:
        _authenticate(request, authorization, hermes_session, state_changing=True)
        proj_path = _resolve_project_or_403(project_name)
        try:
            return checklists.run_item(
                project_name,
                item_id,
                repo_path=proj_path,
                timeout=req.timeout,
                use_worktree=req.use_worktree,
            )
        except KeyError as exc:
            raise HTTPException(status_code=404, detail=str(exc)) from exc

    @app.post("/projects/{project_name}/checklist/run-parallel")
    def run_parallel_checklist(
        project_name: str,
        req: ChecklistRunRequest,
        request: Request,
        authorization: str | None = Header(default=None),
        hermes_session: str | None = Cookie(default=None),
    ) -> dict[str, Any]:
        _authenticate(request, authorization, hermes_session, state_changing=True)
        proj_path = _resolve_project_or_403(project_name)
        return checklists.run_parallel(
            project_name,
            repo_path=proj_path,
            item_ids=req.item_ids,
            max_workers=req.max_workers,
            timeout=req.timeout,
        )

    @app.get("/worktrees")
    def list_worktrees(
        request: Request,
        project: str | None = None,
        authorization: str | None = Header(default=None),
        hermes_session: str | None = Cookie(default=None),
    ) -> dict[str, Any]:
        _authenticate(request, authorization, hermes_session)
        return {"worktrees": hub_store.list_worktrees(project=project)}

    @app.post("/worktrees/{worktree_id}/merge")
    def merge_worktree(
        worktree_id: str,
        request: Request,
        approval_id: str = Query(...),
        job_id: str = Query(...),
        authorization: str | None = Header(default=None),
        hermes_session: str | None = Cookie(default=None),
    ) -> dict[str, Any]:
        _authenticate(request, authorization, hermes_session, state_changing=True)
        wt = hub_store.get_worktree(worktree_id)
        if not wt:
            raise HTTPException(status_code=404, detail="worktree not found")
        proj_path = _resolve_project_or_403(wt["project"])
        job = hub_store.get_job(job_id)
        if not job:
            raise HTTPException(status_code=404, detail="job not found")
        approval = hub_store.get_approval(approval_id)
        try:
            merged = worktrees.approve_and_merge(
                worktree_id,
                repo_path=proj_path,
                job=job,
                approval=approval,
                policy_engine=policy,
                now=clock() if clock else None,
            )
        except PermissionError as exc:
            raise HTTPException(status_code=403, detail=str(exc)) from exc
        except ValueError as exc:
            raise HTTPException(status_code=400, detail=str(exc)) from exc
        except RuntimeError as exc:
            raise HTTPException(status_code=409, detail=str(exc)) from exc
        return {"worktree": merged}

    @app.post("/worktrees/{worktree_id}/discard")
    def discard_worktree(
        worktree_id: str,
        request: Request,
        authorization: str | None = Header(default=None),
        hermes_session: str | None = Cookie(default=None),
    ) -> dict[str, Any]:
        actor = _authenticate(request, authorization, hermes_session, state_changing=True)
        wt = hub_store.get_worktree(worktree_id)
        if not wt:
            raise HTTPException(status_code=404, detail="worktree not found")
        proj_path = _resolve_project_or_403(wt["project"])
        return {"worktree": worktrees.discard(worktree_id, repo_path=proj_path, actor=actor)}

    @app.get("/aeil/attempts/{job_key}")
    def get_aeil_attempts(
        job_key: str,
        request: Request,
        authorization: str | None = Header(default=None),
        hermes_session: str | None = Cookie(default=None),
    ) -> dict[str, Any]:
        _authenticate(request, authorization, hermes_session)
        return {"job_key": job_key, "attempts": hub_store.list_aeil_attempts(job_key)}

    # ---- Heartbeat, GitHub Read-Only, Audit & Traces ----

    @app.get("/heartbeat/{project_name}")
    def get_heartbeat(
        project_name: str,
        request: Request,
        authorization: str | None = Header(default=None),
        hermes_session: str | None = Cookie(default=None),
    ) -> dict[str, Any]:
        _authenticate(request, authorization, hermes_session)
        return {
            "scheduler_enabled": heartbeat.scheduler_enabled,
            "state": hub_store.get_heartbeat_state(project_name),
        }

    @app.post("/heartbeat/{project_name}/enable")
    def set_heartbeat_enabled(
        project_name: str,
        req: HeartbeatEnableRequest,
        request: Request,
        authorization: str | None = Header(default=None),
        hermes_session: str | None = Cookie(default=None),
    ) -> dict[str, Any]:
        _authenticate(request, authorization, hermes_session, state_changing=True)
        return {"state": heartbeat.set_project_enabled(project_name, req.enabled)}

    @app.post("/heartbeat/{project_name}/tick")
    def trigger_heartbeat_tick(
        project_name: str,
        request: Request,
        authorization: str | None = Header(default=None),
        hermes_session: str | None = Cookie(default=None),
    ) -> dict[str, Any]:
        _authenticate(request, authorization, hermes_session, state_changing=True)
        proj_path = _resolve_project_or_403(project_name)
        return heartbeat.tick(project_name, device=hub_node_id, repo_path=proj_path)

    @app.get("/github/pr-status")
    def github_pr_status(
        request: Request,
        repo: str = Query(...),
        pr: int = Query(..., ge=1),
        authorization: str | None = Header(default=None),
        hermes_session: str | None = Cookie(default=None),
    ) -> dict[str, Any]:
        _authenticate(request, authorization, hermes_session)
        if github_client is None:
            raise HTTPException(status_code=503, detail="GitHub read-only client not configured")
        try:
            return github_client.get_pr_check_summary(repo, pr)
        except PermissionError as exc:
            raise HTTPException(status_code=403, detail=str(exc)) from exc
        except Exception as exc:
            raise HTTPException(status_code=502, detail=redact_text(str(exc))) from exc

    @app.get("/audit/log")
    def get_audit_log(
        request: Request,
        limit: int = Query(default=100, ge=1, le=500),
        authorization: str | None = Header(default=None),
        hermes_session: str | None = Cookie(default=None),
    ) -> dict[str, Any]:
        _authenticate(request, authorization, hermes_session)
        return {"entries": hub_store.list_audit(limit=limit)}

    @app.get("/audit/verify")
    def verify_audit(
        request: Request,
        authorization: str | None = Header(default=None),
        hermes_session: str | None = Cookie(default=None),
    ) -> dict[str, Any]:
        _authenticate(request, authorization, hermes_session)
        ok, count, errors = hub_store.verify_audit_chain()
        return {"ok": ok, "verified_entries": count, "errors": errors}

    @app.get("/traces")
    def get_traces(
        request: Request,
        limit: int = Query(default=100, ge=1, le=500),
        authorization: str | None = Header(default=None),
        hermes_session: str | None = Cookie(default=None),
    ) -> dict[str, Any]:
        _authenticate(request, authorization, hermes_session)
        return {"traces": hub_store.list_traces(limit=limit), "metrics": tracer.summarize_metrics(limit=limit)}

    # ---- Worktree Diff, Conflict-Free DAG Planning & Policy-Gated MCP Gateway ----

    @app.get("/worktrees/{worktree_id}/diff")
    def get_worktree_diff(
        worktree_id: str,
        request: Request,
        max_chars: int = Query(default=32000, ge=256, le=128000),
        authorization: str | None = Header(default=None),
        hermes_session: str | None = Cookie(default=None),
    ) -> dict[str, Any]:
        _authenticate(request, authorization, hermes_session)
        try:
            patch = worktrees.get_unified_diff(worktree_id, max_chars=max_chars)
        except KeyError as exc:
            raise HTTPException(status_code=404, detail=str(exc)) from exc
        wt = hub_store.get_worktree(worktree_id) or {}
        return {
            "worktree_id": worktree_id,
            "branch": wt.get("branch", ""),
            "base_branch": wt.get("base_branch", ""),
            "unified_diff": patch,
        }

    @app.post("/projects/{project_name}/checklist/plan-waves")
    def plan_checklist_waves(
        project_name: str,
        payload: dict[str, Any],
        request: Request,
        authorization: str | None = Header(default=None),
        hermes_session: str | None = Cookie(default=None),
    ) -> dict[str, Any]:
        from hermes.dag_planner import plan_conflict_free_waves

        _authenticate(request, authorization, hermes_session, state_changing=True)
        proj_path = _resolve_project_or_403(project_name)
        tasks = payload.get("tasks")
        if not isinstance(tasks, list):
            raise HTTPException(status_code=400, detail="payload must contain a 'tasks' list")
        try:
            return plan_conflict_free_waves(tasks, repo_path=proj_path)
        except ValueError as exc:
            raise HTTPException(status_code=400, detail=str(exc)) from exc

    @app.get("/mcp/tools")
    def list_mcp_tools(
        request: Request,
        authorization: str | None = Header(default=None),
        hermes_session: str | None = Cookie(default=None),
    ) -> dict[str, Any]:
        _authenticate(request, authorization, hermes_session)
        return {"tools": mcp_gateway.list_tools()}

    @app.post("/mcp/call")
    def call_mcp_tool_endpoint(
        payload: dict[str, Any],
        request: Request,
        authorization: str | None = Header(default=None),
        hermes_session: str | None = Cookie(default=None),
    ) -> dict[str, Any]:
        actor = _authenticate(request, authorization, hermes_session, state_changing=True)
        name = str(payload.get("name", "")).strip()
        arguments = payload.get("arguments") if isinstance(payload.get("arguments"), dict) else {}
        res = mcp_gateway.call_tool(name, arguments, actor=actor)
        if res.get("denied"):
            raise HTTPException(status_code=403, detail=res.get("error", "tool denied by policy"))
        return res

    @app.get("/mcp/external-config")
    def get_external_mcp_config(
        request: Request,
        local_only: bool = Query(default=False),
        project: str | None = None,
        authorization: str | None = Header(default=None),
        hermes_session: str | None = Cookie(default=None),
    ) -> dict[str, Any]:
        _authenticate(request, authorization, hermes_session)
        proj_str = ""
        if project:
            proj_str = str(_resolve_project_or_403(project))
        candidate_origin = f"{request.url.scheme}://{request.url.netloc}" if request.url.netloc else ""
        hub_origin = candidate_origin if candidate_origin in origins else (origins[0] if origins else "http://127.0.0.1:8765")
        return {
            "local_only": local_only,
            "servers": build_external_mcp_configs(
                hub_origin=hub_origin,
                local_only_project=local_only,
                enable_serena_lsp=bool(proj_str),
                project_path=proj_str,
            ),
        }

    default_state_dir = (
        Path(hub_store.db_path).parent
        if str(hub_store.db_path) != ":memory:"
        else (Path.cwd() / ".hermes")
    )
    eff_ontology_path = Path(ontology_path).expanduser().resolve() if ontology_path else (default_state_dir / "ontology.jsonl")
    eff_ledger_path = Path(ledger_path).expanduser().resolve() if ledger_path else (default_state_dir / "runs.jsonl")
    eff_repo_path = Path(repo_path).expanduser().resolve() if repo_path else None
    repo_registry = RepoRegistry(default_state_dir / "repos.json", allowed_roots=roots)
    slack_nonce_store = SlackNonceStore(default_state_dir / "slack_nonces.json")
    _ont_cache: dict[str, Any] = {"sig": None, "store": None}

    def _get_ontology_store() -> OntologyStore:
        try:
            st = eff_ontology_path.stat()
            sig: tuple[int, int] | None = (st.st_mtime_ns, st.st_size)
        except OSError:
            sig = None
        if _ont_cache["store"] is not None and _ont_cache["sig"] == sig:
            return _ont_cache["store"]
        loaded = OntologyStore(eff_ontology_path)
        _ont_cache["sig"] = sig
        _ont_cache["store"] = loaded
        return loaded

    def _invalidate_ontology_cache() -> None:
        _ont_cache["sig"] = None
        _ont_cache["store"] = None

    def _resolve_run_repo(repo_name: str | None) -> Path:
        clean = (repo_name or "").strip()
        if eff_repo_path is not None and eff_repo_path.is_dir():
            if not clean or eff_repo_path.name == clean:
                return eff_repo_path
        if clean:
            if repo_registry.has_repo(clean):
                reg_path = repo_registry.resolve_local_repo(clean)
                if reg_path is not None:
                    return reg_path
                raise DecisionError(409, f"repository '{clean}' is registered without a valid local checkout")
            return _resolve_project_or_403(clean)
        raise HTTPException(status_code=400, detail="target repository not configured (start hub with --repo)")

    def _resolve_run_repo_optional(repo_name: str | None) -> Path | None:
        clean = (repo_name or "").strip()
        if eff_repo_path is not None and eff_repo_path.is_dir():
            if not clean or eff_repo_path.name == clean:
                return eff_repo_path
        if clean:
            return repo_registry.resolve_local_repo(clean)
        return None

    def _scan_ledger_repo_names() -> set[str]:
        names: set[str] = set()
        if not eff_ledger_path.is_file():
            return names
        try:
            for line in eff_ledger_path.read_text(encoding="utf-8").splitlines():
                if not line.strip():
                    continue
                try:
                    rec = json.loads(line)
                except json.JSONDecodeError:
                    continue
                if isinstance(rec, dict):
                    rname = str(rec.get("repo") or "").strip()
                    if rname:
                        names.add(rname)
        except OSError:
            pass
        return names

    @app.get("/api/repos")
    def list_registered_repos(
        request: Request,
        authorization: str | None = Header(default=None),
        hermes_session: str | None = Cookie(default=None),
    ) -> dict[str, Any]:
        _authenticate(request, authorization, hermes_session)
        by_name: dict[str, dict[str, Any]] = {}
        if eff_repo_path is not None and eff_repo_path.is_dir():
            by_name[eff_repo_path.name] = {
                "name": eff_repo_path.name,
                "local_path": str(eff_repo_path),
                "default_branch": "main",
                "is_local_git": (eff_repo_path / ".git").exists(),
                "primary": True,
            }
        for rec in repo_registry.list_repos():
            if eff_repo_path is not None and rec["name"] == eff_repo_path.name:
                continue
            by_name[rec["name"]] = {**rec, "primary": False}
        for rname in _scan_ledger_repo_names():
            if rname not in by_name:
                by_name[rname] = {"name": rname, "local_path": "", "default_branch": "main", "is_local_git": False, "primary": False}
        repos_out = [by_name[k] for k in sorted(by_name)]
        return {"repos": repos_out, "count": len(repos_out)}

    @app.post("/api/repos")
    def register_repo_endpoint(
        payload: RepoRegisterRequest,
        request: Request,
        authorization: str | None = Header(default=None),
        hermes_session: str | None = Cookie(default=None),
    ) -> dict[str, Any]:
        actor = _authenticate(request, authorization, hermes_session, state_changing=True)
        clean_name = payload.name.strip()
        if eff_repo_path is not None and clean_name == eff_repo_path.name:
            if payload.local_path.strip() and Path(payload.local_path).expanduser().resolve(strict=False) != eff_repo_path:
                raise HTTPException(status_code=409, detail=f"cannot override hub primary repository '{clean_name}'")
        try:
            entry = repo_registry.register_repo(
                clean_name,
                local_path=payload.local_path,
                remote_url=payload.remote_url,
                default_branch=payload.default_branch,
            )
        except ValueError as exc:
            raise HTTPException(status_code=400, detail=str(exc)) from exc
        hub_store.append_audit(event_type="repo_registered", actor=actor, details={"repo": entry["name"], "is_local_git": entry["is_local_git"]})
        return {"ok": True, "repo": entry}

    @app.get("/api/scorecard")
    def get_reliability_scorecard(
        request: Request,
        repo: str | None = Query(default=None),
        authorization: str | None = Header(default=None),
        hermes_session: str | None = Cookie(default=None),
    ) -> dict[str, Any]:
        _authenticate(request, authorization, hermes_session)
        return compute_reliability_scorecard(eff_ledger_path, eff_ontology_path, repo_filter=repo or "")

    @app.post("/api/ingest/run")
    def ingest_ci_run(
        payload: RunIngestRequest,
        request: Request,
        authorization: str | None = Header(default=None),
        hermes_session: str | None = Cookie(default=None),
    ) -> dict[str, Any]:
        actor = _authenticate_ingest(request, authorization, hermes_session)
        data = payload.model_dump()
        if data.get("agent_exit") is None:
            data.pop("agent_exit", None)
        try:
            res = ingest_run_telemetry(eff_ledger_path, eff_ontology_path, data)
        except ValueError as exc:
            raise HTTPException(status_code=400, detail=str(exc)) from exc
        _invalidate_ontology_cache()
        if not res.get("duplicate"):
            hub_store.append_audit(
                event_type="run_ingested",
                actor=actor,
                details={"task_id": res["task_id"], "repo": res["repo"], "status": res["status"]},
            )
        return res

    @app.post("/api/integrations/slack/interactions")
    async def slack_interactions_endpoint(request: Request) -> dict[str, Any]:
        signing_secret = os.environ.get("HERMES_SLACK_SIGNING_SECRET", "").strip()
        if not signing_secret:
            raise HTTPException(status_code=503, detail="Slack integration not configured (HERMES_SLACK_SIGNING_SECRET unset)")
        ts = request.headers.get("x-slack-request-timestamp", "")
        sig = request.headers.get("x-slack-signature", "")
        if not ts or not sig:
            raise HTTPException(status_code=401, detail="missing Slack request signature headers")

        max_body_bytes = 256 * 1024
        buf = bytearray()
        async for chunk in request.stream():
            if len(buf) + len(chunk) > max_body_bytes:
                raise HTTPException(status_code=413, detail="Slack interaction payload exceeds 256 KiB limit")
            buf.extend(chunk)
        raw_body = bytes(buf)

        if not verify_slack_signature(signing_secret, ts, raw_body, sig):
            raise HTTPException(status_code=401, detail="invalid Slack request signature")

        body_text = raw_body.decode("utf-8", errors="replace")
        content_type = (request.headers.get("content-type") or "").lower()
        try:
            if "application/x-www-form-urlencoded" in content_type:
                parsed = urllib.parse.parse_qs(body_text, keep_blank_values=False)
                raw_payload = (parsed.get("payload") or [""])[0]
                slack_payload = json.loads(raw_payload)
            else:
                slack_payload = json.loads(body_text)
        except (ValueError, json.JSONDecodeError) as exc:
            raise HTTPException(status_code=400, detail=f"invalid Slack interaction JSON: {exc}") from exc

        try:
            outcome = await asyncio.to_thread(
                handle_slack_interaction,
                slack_payload,
                signing_secret=signing_secret,
                seen_nonces=slack_nonce_store,
                repo_path=eff_repo_path,
                ontology_path=eff_ontology_path,
                ledger_path=eff_ledger_path,
                repo_resolver=_resolve_run_repo,
            )
        except DecisionError as exc:
            raise HTTPException(status_code=exc.status_code, detail=exc.detail) from exc
        _invalidate_ontology_cache()
        res = outcome["result"]
        hub_store.append_audit(
            event_type="slack_decision",
            actor=str(res.get("actor") or "slack"),
            details={"task_id": res.get("task_id"), "repo": res.get("repo"), "status": res.get("status")},
        )
        return outcome["response"]

    @app.get("/api/ontology")
    def get_ontology_snapshot(
        request: Request,
        authorization: str | None = Header(default=None),
        hermes_session: str | None = Cookie(default=None),
    ) -> dict[str, Any]:
        _authenticate(request, authorization, hermes_session)
        try:
            snap = _get_ontology_store().export_snapshot()
        except OSError as exc:
            raise HTTPException(status_code=503, detail=f"ontology store unavailable: {exc}") from exc
        snap["action_types"] = [
            {
                "name": spec.name,
                "risk_tier": spec.risk_tier,
                "requires_human_approval": spec.requires_human_approval,
                "description": spec.description,
            }
            for spec in ACTION_REGISTRY.values()
        ]
        return snap

    @app.get("/api/ontology/lineage/{object_id:path}")
    def get_ontology_lineage(
        object_id: str,
        request: Request,
        authorization: str | None = Header(default=None),
        hermes_session: str | None = Cookie(default=None),
    ) -> dict[str, Any]:
        _authenticate(request, authorization, hermes_session)
        try:
            return _get_ontology_store().lineage(object_id)
        except KeyError:
            safe_id = redact_text(object_id)[:120]
            raise HTTPException(status_code=404, detail=f"unknown ontology object_id '{safe_id}'")
        except OSError as exc:
            raise HTTPException(status_code=503, detail=f"ontology store unavailable: {exc}") from exc

    @app.get("/api/runs")
    def list_cli_runs(
        request: Request,
        limit: int = Query(default=50, ge=1, le=200),
        repo: str | None = Query(default=None),
        authorization: str | None = Header(default=None),
        hermes_session: str | None = Cookie(default=None),
    ) -> dict[str, Any]:
        _authenticate(request, authorization, hermes_session)
        try:
            payload = list_pending_runs(
                eff_repo_path,
                eff_ledger_path,
                limit=limit,
                repo_filter=repo,
                repo_resolver=_resolve_run_repo_optional,
            )
        except DecisionError as exc:
            raise HTTPException(status_code=exc.status_code, detail=exc.detail) from exc
        payload["sandbox"] = detect_sandbox_runtime()
        return payload

    @app.post("/api/runs/{task_id}/approve-merge")
    def approve_and_merge_run(
        task_id: str,
        request: Request,
        authorization: str | None = Header(default=None),
        hermes_session: str | None = Cookie(default=None),
    ) -> dict[str, Any]:
        actor = _authenticate(request, authorization, hermes_session, state_changing=True)
        try:
            res = approve_and_merge_task(
                eff_repo_path,
                eff_ontology_path,
                eff_ledger_path,
                task_id,
                actor=actor,
                source_label="Ops Console",
                repo_resolver=_resolve_run_repo,
            )
        except DecisionError as exc:
            raise HTTPException(status_code=exc.status_code, detail=exc.detail) from exc
        _invalidate_ontology_cache()
        hub_store.append_audit(
            event_type="run_approved_merged",
            actor=actor,
            details={
                "task_id": task_id,
                "branch": res["branch"],
                "base_branch": res["base_branch"],
                "verified_commit": res["verified_commit"],
                "commit_sha": res["commit_sha"],
                "repo": res["repo"],
            },
        )
        return res

    @app.post("/api/runs/{task_id}/discard")
    def discard_run_branch(
        task_id: str,
        request: Request,
        authorization: str | None = Header(default=None),
        hermes_session: str | None = Cookie(default=None),
    ) -> dict[str, Any]:
        actor = _authenticate(request, authorization, hermes_session, state_changing=True)
        try:
            res = discard_task_branch(
                eff_repo_path,
                eff_ontology_path,
                eff_ledger_path,
                task_id,
                actor=actor,
                source_label="Ops Console",
                repo_resolver=_resolve_run_repo,
            )
        except DecisionError as exc:
            raise HTTPException(status_code=exc.status_code, detail=exc.detail) from exc
        _invalidate_ontology_cache()
        hub_store.append_audit(
            event_type="run_discarded",
            actor=actor,
            details={"task_id": task_id, "branch": res["branch"], "deleted": res["deleted"], "repo": res["repo"]},
        )
        return res

    @app.post("/api/actions/evaluate")
    def evaluate_governed_action(
        req: ActionEvaluateRequest,
        request: Request,
        authorization: str | None = Header(default=None),
        hermes_session: str | None = Cookie(default=None),
    ) -> dict[str, Any]:
        actor = _authenticate(request, authorization, hermes_session, state_changing=True)
        effective_params = dict(req.params)
        authoritative_source = "request"
        if req.action_type == "ApproveAndMerge":
            try:
                ont = _get_ontology_store()
            except OSError:
                ont = None
            verdict_obj = None
            if ont is not None:
                # Resolve authoritative VerificationVerdict from OntologyStore so callers cannot spoof verdicts.
                suffix = req.target_id.split(":", 1)[1] if ":" in req.target_id else ""
                if suffix:
                    verdict_obj = ont.get_object(f"verdict:{suffix}")
                if verdict_obj is None and ont.get_object(req.target_id) is not None:
                    graph = ont.lineage(req.target_id)
                    for obj in graph.get("objects", []):
                        if obj.get("object_type") == "VerificationVerdict":
                            verdict_obj = ont.get_object(str(obj.get("object_id")))
                            break
            if verdict_obj is not None:
                props = verdict_obj.get("properties") or {}
                effective_params["verdict_status"] = props.get("status")
                effective_params["secret_findings"] = props.get("secret_findings")
                authoritative_source = str(verdict_obj.get("object_id") or "ontology")

        decision = evaluate_action(
            ActionProposal(
                action_type=req.action_type,
                actor=actor,
                target_id=req.target_id,
                params=effective_params,
            )
        )
        hub_store.append_audit(
            event_type="action_evaluated",
            actor=actor,
            details={
                "action_type": decision.action_type,
                "target_id": req.target_id,
                "allowed": decision.allowed,
                "risk_tier": decision.risk_tier,
                "authoritative_source": authoritative_source,
                "reason": decision.reason,
            },
        )
        return {
            "action_type": decision.action_type,
            "actor": actor,
            "target_id": req.target_id,
            "allowed": decision.allowed,
            "risk_tier": decision.risk_tier,
            "requires_human_approval": decision.requires_human_approval,
            "reason": decision.reason,
            "failed_preconditions": list(decision.failed_preconditions),
            "authoritative_source": authoritative_source,
        }

    return app


def _parse_csv_env(raw: str | None) -> list[str]:
    return [part.strip() for part in (raw or "").split(",") if part.strip()]


def _discover_root_projects(roots: list[str]) -> list[Path]:
    found: list[Path] = []
    for r in roots:
        root_path = Path(r).expanduser()
        if not root_path.is_dir():
            continue
        for p in sorted(root_path.iterdir()):
            if p.is_dir() and not p.name.startswith("."):
                found.append(p)
    return found


def main(argv: list[str] | None = None) -> None:  # pragma: no cover - CLI entrypoint
    import uvicorn
    from hermes.kernel.config import load_repo_config

    parser = argparse.ArgumentParser(description="Run Hermes Agent PMO control plane hub")
    parser.add_argument("--host", default=os.environ.get("HERMES_HUB_HOST", "127.0.0.1"))
    parser.add_argument("--port", type=int, default=int(os.environ.get("HERMES_HUB_PORT", "8765")))
    parser.add_argument("--db", default=os.environ.get("HERMES_DB_PATH", str(Path.home() / ".overseer" / "hermes.sqlite")))
    parser.add_argument("--root", action="append", default=None)
    parser.add_argument("--repo", default=os.environ.get("HERMES_REPO_PATH", ""), help="Repo path to load .hermes.toml state paths")
    parser.add_argument("--ontology", default=os.environ.get("HERMES_ONTOLOGY_PATH", ""), help="Path to ontology.jsonl")
    parser.add_argument("--ledger", default=os.environ.get("HERMES_LEDGER_PATH", ""), help="Path to runs.jsonl")
    parser.add_argument("--demo-fake", action="store_true", help="Use FakeProvider for local demo/testing")
    parser.add_argument(
        "--allow-insecure-no-auth",
        action="store_true",
        help="Allow running without HERMES_ACCESS_TOKEN (INSECURE — local development only)",
    )
    args = parser.parse_args(argv)

    if not os.environ.get("HERMES_ACCESS_TOKEN", "").strip() and not args.allow_insecure_no_auth:
        print(
            "Refusing to start Hermes Hub without HERMES_ACCESS_TOKEN set. "
            "Set HERMES_ACCESS_TOKEN or pass --allow-insecure-no-auth for local development only.",
            file=sys.stderr,
        )
        raise SystemExit(2)

    if args.root:
        roots = [r for raw in args.root for r in _parse_csv_env(raw)]
    else:
        roots = _parse_csv_env(os.environ.get("ALLOWED_PROJECT_ROOTS")) or [str(Path.home() / "Projects")]

    allowed_origins = [f"http://{h}:{args.port}" for h in ("127.0.0.1", "localhost")]
    for origin in _parse_csv_env(os.environ.get("HERMES_ALLOWED_ORIGINS")):
        if origin not in allowed_origins:
            allowed_origins.append(origin)

    eff_repo = args.repo.strip() or None
    eff_ontology = args.ontology.strip() or None
    eff_ledger = args.ledger.strip() or None
    if eff_repo and (not eff_ontology or not eff_ledger):
        repo_cfg = load_repo_config(eff_repo)
        eff_ontology = eff_ontology or repo_cfg.ontology
        eff_ledger = eff_ledger or repo_cfg.ledger

    providers = (
        {"claude": FakeProvider("claude"), "codex": FakeProvider("codex"), "gemini": FakeProvider("gemini"), "local": FakeProvider("local")}
        if args.demo_fake
        else None
    )
    config = load_config()
    app = create_hub_app(
        store=HermesStore(args.db),
        allowed_roots=roots,
        providers=providers,
        pmo_config=config,
        allowed_origins=allowed_origins,
        allow_unauthenticated=args.allow_insecure_no_auth,
        ontology_path=eff_ontology,
        ledger_path=eff_ledger,
        repo_path=eff_repo,
    )
    beat = app.state.heartbeat

    def projects() -> list[Path]:
        return _discover_root_projects(roots)

    beat.start(projects, device="mac-studio", interval=float((config or {}).get("heartbeat_seconds", 3600)),
               poll=max(60.0, float((config or {}).get("check_seconds", 300))))
    uvicorn.run(app, host=args.host, port=args.port)


if __name__ == "__main__":
    main()
