"""Hermes Agent v2.1 FastAPI control plane hub (:8765 / Tailscale Serve :8443)."""

from __future__ import annotations

import argparse
import base64
import datetime as dt
import html
import json
import os
import re
import sys
import threading
import uuid
from pathlib import Path
from typing import Any

try:
    import fcntl
except ImportError:  # pragma: no cover - non-POSIX fallback
    fcntl = None  # type: ignore[assignment]

from fastapi import Cookie, FastAPI, Header, HTTPException, Query, Request, Response
from fastapi.responses import HTMLResponse, JSONResponse, StreamingResponse
from pydantic import BaseModel, Field

from hermes.antigravity_adapter import AntigravityAdapter
from hermes.approvals.gate import evaluate_merge_policy
from hermes.checklist import ChecklistEngine, VALID_CHECKLIST_AGENTS, VALID_CHECKLIST_STATUSES
from hermes.dispatcher import NodeDispatcher
from hermes.events import EventBus
from hermes.github_readonly import GitHubReadOnlyClient
from hermes.heartbeat import HeartbeatScheduler
from hermes.kernel.ontology import OntologyLink, OntologyObject, OntologyStore
from hermes.kernel.redaction import redact_structure
from hermes.kernel.worktree import git_summary, merge_preflight, run_git
from hermes.mcp_hub import HermesMCPGateway, build_external_mcp_configs
from hermes.notifications import NotificationDispatcher
from hermes.ops_brief import build_brief, send_digest
from hermes.pmo import load_config, make_controller
from hermes.policy import (
    ACTION_REGISTRY,
    AGENT_ACTORS,
    ActionProposal,
    Decision,
    PolicyEngine,
    PolicyRequest,
    State,
    evaluate_action,
    resolve_project_by_name,
)
from hermes.providers import AgentProvider, FakeProvider, LocalModelProvider, SubscriptionCLIProvider
from hermes.readiness import run_readiness_audit
from hermes.redaction import redact_text
from hermes.router import MultiAgentRouter
from hermes.sandbox import CLAUDE_CONFINED, CODEX_CONFINED, detect_sandbox_runtime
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


def create_hub_app(
    *,
    store: HermesStore | None = None,
    allowed_roots: list[str | Path] | None = None,
    providers: dict[str, AgentProvider] | None = None,
    operator_token: str | None = None,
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
) -> FastAPI:
    hub_store = store or HermesStore(":memory:")
    hub_store.recover_on_startup()
    tracer = HermesTracer(hub_store)
    events = EventBus()

    roots = [Path(r) for r in (allowed_roots or [Path.cwd()])]
    op_token = (operator_token if operator_token is not None else os.environ.get("HERMES_ACCESS_TOKEN", "")).strip()
    n_token = (node_auth_token if node_auth_token is not None else os.environ.get("NODE_AUTH_TOKEN", "")).strip()
    origins = allowed_origins or ["http://127.0.0.1:8765", "http://localhost:8765"]
    sessions = SessionManager(access_token=op_token)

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

    wt_dir = worktree_root or (Path(hub_store.db_path).parent / "worktrees" if str(hub_store.db_path) != ":memory:" else Path("/tmp/hermes-worktrees"))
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
        "gemini": SubscriptionCLIProvider(name="gemini", binary="gemini"),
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

    app = FastAPI(title="Hermes Agent PMO Hub", version="2.1.0")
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
    def serve_sandboxed_preview(artifact_name: str) -> Response:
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
        client_host = request.client.host if request.client else None
        ts_login = extract_tailscale_identity(request.headers, client_host)
        effective_actor = (ts_login or req.actor).strip()
        if not effective_actor or effective_actor.lower() in AGENT_ACTORS:
            raise HTTPException(status_code=403, detail="model/agent actor cannot unlock operator session")
        cookie_val = sessions.unlock(req.token, actor=effective_actor)
        if not cookie_val:
            raise HTTPException(status_code=401, detail="invalid access token")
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
    def chat_health() -> dict[str, Any]:
        return {
            "ok": True,
            "version": "2.1.0",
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
        if not req_actor or req_actor.lower() in AGENT_ACTORS or auth_actor.strip().lower() in AGENT_ACTORS:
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
        if not req_actor or req_actor.lower() in AGENT_ACTORS or auth_actor.strip().lower() in AGENT_ACTORS:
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
    _ont_cache: dict[str, Any] = {"sig": None, "store": None}
    _run_decision_lock = threading.Lock()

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

    def _list_live_hermes_branches(target_repo: Path | None) -> dict[str, str]:
        if target_repo is None or not target_repo.is_dir():
            return {}
        proc = run_git(target_repo, "for-each-ref", "--format=%(refname:short)\t%(objectname)", "refs/heads/hermes/")
        if proc.returncode != 0:
            return {}
        out: dict[str, str] = {}
        for line in proc.stdout.splitlines():
            if "\t" in line:
                name, sha = line.split("\t", 1)
                if name.strip() and sha.strip():
                    out[name.strip()] = sha.strip()
        return out

    def _resolve_run_repo(repo_name: str | None) -> Path:
        if eff_repo_path is not None and eff_repo_path.is_dir():
            if not repo_name or eff_repo_path.name == repo_name:
                return eff_repo_path
        if repo_name:
            return _resolve_project_or_403(repo_name)
        raise HTTPException(status_code=400, detail="target repository not configured (start hub with --repo)")

    def _append_run_ledger(entry: dict[str, Any]) -> None:
        eff_ledger_path.parent.mkdir(parents=True, exist_ok=True)
        line = json.dumps(redact_structure(entry, strip_sensitive_keys=True), sort_keys=True) + "\n"
        with eff_ledger_path.open("a", encoding="utf-8") as fh:
            if fcntl is not None:
                fcntl.flock(fh.fileno(), fcntl.LOCK_EX)
            try:
                fh.write(line)
                fh.flush()
            finally:
                if fcntl is not None:
                    fcntl.flock(fh.fileno(), fcntl.LOCK_UN)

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
        authorization: str | None = Header(default=None),
        hermes_session: str | None = Cookie(default=None),
    ) -> dict[str, Any]:
        _authenticate(request, authorization, hermes_session)
        all_runs: list[dict[str, Any]] = []
        if eff_ledger_path.is_file():
            try:
                lines = eff_ledger_path.read_text(encoding="utf-8").splitlines()
            except OSError as exc:
                raise HTTPException(status_code=503, detail=f"run ledger unavailable: {exc}") from exc
            for line in lines:
                if line.strip():
                    try:
                        rec = json.loads(line)
                    except json.JSONDecodeError:
                        continue
                    if isinstance(rec, dict):
                        all_runs.append(rec)
        total_count = len(all_runs)
        latest_status: dict[str, str] = {}
        for rec in all_runs:
            tid = rec.get("task_id")
            if isinstance(tid, str) and tid:
                latest_status[tid] = str(rec.get("status") or rec.get("outcome") or "")
        live_branches = _list_live_hermes_branches(eff_repo_path)
        runs: list[dict[str, Any]] = []
        for rec in reversed(all_runs[-limit:]):
            item = dict(rec)
            branch = str(item.get("branch") or "")
            tid = str(item.get("task_id") or "")
            verified_commit = str(item.get("verified_commit") or "").strip()
            tip_sha = live_branches.get(branch, "")
            avail = bool(tip_sha)
            tip_matches = bool(verified_commit and tip_sha == verified_commit)
            cur_st = latest_status.get(tid, str(item.get("status") or ""))
            item["branch_available"] = avail
            item["branch_tip_matches_verified"] = tip_matches
            item["can_approve_merge"] = bool(avail and tip_matches and cur_st in ("verified_unmerged", "merge_blocked"))
            runs.append(item)
        return {
            "runs": runs,
            "count": len(runs),
            "total_count": total_count,
            "sandbox": detect_sandbox_runtime(),
        }

    @app.post("/api/runs/{task_id}/approve-merge")
    def approve_and_merge_run(
        task_id: str,
        request: Request,
        authorization: str | None = Header(default=None),
        hermes_session: str | None = Cookie(default=None),
    ) -> dict[str, Any]:
        actor = _authenticate(request, authorization, hermes_session, state_changing=True)
        if not re.fullmatch(r"[A-Za-z0-9._-]{1,100}", task_id):
            raise HTTPException(status_code=400, detail="invalid task_id format")
        with _run_decision_lock:
            ont = _get_ontology_store()
            wt_obj = ont.get_object(f"wt:{task_id}")
            verdict_obj = ont.get_object(f"verdict:{task_id}")
            if wt_obj is None or verdict_obj is None:
                raise HTTPException(status_code=404, detail=f"verified worktree/verdict not found for '{task_id}'")
            v_props = verdict_obj.get("properties") or {}
            wt_props = wt_obj.get("properties") or {}
            branch = str(wt_props.get("branch") or "").strip()
            if not branch.startswith("hermes/") or ".." in branch or branch.startswith("-"):
                raise HTTPException(status_code=403, detail="refusing to merge non-hermes branch")

            # Authoritative governed action check (never trusts client-supplied verdict fields).
            decision = evaluate_action(
                ActionProposal(
                    action_type="ApproveAndMerge",
                    actor=actor,
                    target_id=f"wt:{task_id}",
                    params={
                        "verdict_status": v_props.get("status"),
                        "secret_findings": v_props.get("secret_findings"),
                        "approved": True,
                    },
                )
            )
            if not decision.allowed:
                raise HTTPException(status_code=403, detail=decision.reason)

            # Bind deferred approval to the exact verified commit SHA and per-run target branch.
            verified_commit = str(v_props.get("verified_commit") or wt_props.get("verified_commit") or "").strip()
            if not re.fullmatch(r"[0-9a-fA-F]{40,64}", verified_commit):
                raise HTTPException(
                    status_code=409,
                    detail="run does not record a pinned verified commit SHA; re-verify before merging",
                )
            eff_base_branch = str(wt_props.get("base_branch") or "").strip()
            if not eff_base_branch or eff_base_branch == "HEAD" or ".." in eff_base_branch or eff_base_branch.startswith("-"):
                raise HTTPException(
                    status_code=409,
                    detail="run does not record a valid per-run target branch (base_branch); cannot merge safely",
                )

            repo_name = ""
            try:
                graph = ont.lineage(f"task:{task_id}")
                for obj in graph.get("objects", []):
                    if obj.get("object_type") == "MergedCommit":
                        raise HTTPException(status_code=409, detail=f"run '{task_id}' has already been merged")
                    if obj.get("object_type") == "Repository":
                        repo_name = str((obj.get("properties") or {}).get("name") or "")
            except KeyError:
                pass
            target_repo = _resolve_run_repo(repo_name or None)
            pol_decision, pol_reason = evaluate_merge_policy(project=target_repo.name, repo_path=target_repo)
            if pol_decision == Decision.DENY:
                raise HTTPException(status_code=403, detail=pol_reason)

            if run_git(target_repo, "rev-parse", "--verify", f"refs/heads/{eff_base_branch}").returncode != 0:
                raise HTTPException(status_code=409, detail=f"recorded target branch '{eff_base_branch}' does not exist locally")

            tip_proc = run_git(target_repo, "rev-parse", "--verify", f"refs/heads/{branch}")
            if tip_proc.returncode != 0:
                raise HTTPException(status_code=404, detail=f"verified branch '{branch}' does not exist locally")
            tip_sha = tip_proc.stdout.strip()
            if tip_sha != verified_commit:
                raise HTTPException(
                    status_code=409,
                    detail=(
                        f"branch '{branch}' tip ({tip_sha[:12]}) no longer matches verified commit "
                        f"({verified_commit[:12]}); refusing to merge unverified commits"
                    ),
                )
            if run_git(target_repo, "rev-parse", "--verify", f"{verified_commit}^{{commit}}").returncode != 0:
                raise HTTPException(status_code=409, detail=f"verified commit '{verified_commit[:12]}' not found in repository")

            summary = git_summary(target_repo)
            current_branch = str(summary.get("branch") or "")
            if not current_branch or current_branch == "HEAD":
                raise HTTPException(
                    status_code=409,
                    detail=f"base repository is in detached HEAD state; checkout '{eff_base_branch}' before merging",
                )
            if current_branch != eff_base_branch:
                raise HTTPException(
                    status_code=409,
                    detail=(
                        f"repository is currently on '{current_branch}', but this run targets '{eff_base_branch}'; "
                        f"checkout '{eff_base_branch}' before approving"
                    ),
                )
            if run_git(target_repo, "status", "--porcelain").stdout.strip():
                raise HTTPException(status_code=409, detail="base repository has uncommitted changes; commit or stash before merging")

            preflight = merge_preflight(target_repo, eff_base_branch, verified_commit)
            if not preflight.get("clean"):
                conflicts = ", ".join(preflight.get("conflicts") or [])
                raise HTTPException(status_code=409, detail=f"merge conflict preflight failed: {conflicts}")

            mg = run_git(target_repo, "merge", "--no-ff", verified_commit, "-m", f"Hermes verified merge ({task_id})")
            if mg.returncode != 0:
                run_git(target_repo, "merge", "--abort")
                raise HTTPException(status_code=409, detail=f"git merge failed: {mg.stderr.strip()[:200]}")
            if run_git(target_repo, "merge-base", "--is-ancestor", verified_commit, eff_base_branch).returncode != 0:
                raise HTTPException(
                    status_code=500,
                    detail=f"post-merge check failed: {eff_base_branch} does not contain verified commit {verified_commit[:12]}",
                )
            head_sha = run_git(target_repo, "rev-parse", "HEAD").stdout.strip()
            # Atomically delete the preserved branch only if it still points to the verified commit.
            run_git(target_repo, "update-ref", "-d", f"refs/heads/{branch}", verified_commit)

            apr_id = f"approval:console-{uuid.uuid4().hex[:8]}"
            ont.put_object(
                OntologyObject(
                    "ApprovalAction",
                    apr_id,
                    {
                        "action_type": "ApproveAndMerge",
                        "actor": actor,
                        "approved": True,
                        "verified_commit": verified_commit,
                        "base_branch": eff_base_branch,
                        "reason": "approved via Ops Console",
                    },
                )
            )
            ont.put_link(OntologyLink("authorizes", apr_id, f"verdict:{task_id}"))
            commit_oid = f"commit:{head_sha[:12]}"
            ont.put_object(
                OntologyObject(
                    "MergedCommit",
                    commit_oid,
                    {
                        "commit_sha": head_sha,
                        "verified_commit": verified_commit,
                        "branch": eff_base_branch,
                        "merged": True,
                    },
                )
            )
            ont.put_link(OntologyLink("produces", apr_id, commit_oid))
            _invalidate_ontology_cache()
            _append_run_ledger(
                {
                    "task_id": task_id,
                    "repo": target_repo.name,
                    "base_branch": eff_base_branch,
                    "started_at": dt.datetime.now(dt.timezone.utc).isoformat(),
                    "outcome": "verified",
                    "status": "merged",
                    "commit_sha": head_sha,
                    "verified_commit": verified_commit,
                    "branch": branch,
                    "branch_preserved": False,
                    "approval_id": apr_id,
                    "actor": actor,
                }
            )
            hub_store.append_audit(
                event_type="run_approved_merged",
                actor=actor,
                details={
                    "task_id": task_id,
                    "branch": branch,
                    "base_branch": eff_base_branch,
                    "verified_commit": verified_commit,
                    "commit_sha": head_sha,
                    "repo": target_repo.name,
                },
            )
            return {
                "ok": True,
                "task_id": task_id,
                "status": "merged",
                "base_branch": eff_base_branch,
                "verified_commit": verified_commit,
                "commit_sha": head_sha,
                "branch": branch,
                "actor": actor,
            }

    @app.post("/api/runs/{task_id}/discard")
    def discard_run_branch(
        task_id: str,
        request: Request,
        authorization: str | None = Header(default=None),
        hermes_session: str | None = Cookie(default=None),
    ) -> dict[str, Any]:
        actor = _authenticate(request, authorization, hermes_session, state_changing=True)
        if not re.fullmatch(r"[A-Za-z0-9._-]{1,100}", task_id):
            raise HTTPException(status_code=400, detail="invalid task_id format")
        decision = evaluate_action(ActionProposal("DiscardWorktree", actor=actor, target_id=f"wt:{task_id}", params={}))
        if not decision.allowed:
            raise HTTPException(status_code=403, detail=decision.reason)

        with _run_decision_lock:
            ont = _get_ontology_store()
            wt_obj = ont.get_object(f"wt:{task_id}")
            if wt_obj is None:
                raise HTTPException(status_code=404, detail=f"worktree not found for '{task_id}'")
            branch = str((wt_obj.get("properties") or {}).get("branch") or "").strip()
            if not branch.startswith("hermes/") or ".." in branch or branch.startswith("-"):
                raise HTTPException(status_code=403, detail="refusing to discard non-hermes branch")

            repo_name = ""
            try:
                graph = ont.lineage(f"task:{task_id}")
                for obj in graph.get("objects", []):
                    if obj.get("object_type") == "MergedCommit":
                        raise HTTPException(status_code=409, detail=f"run '{task_id}' is already merged and cannot be discarded")
                    if obj.get("object_type") == "Repository":
                        repo_name = str((obj.get("properties") or {}).get("name") or "")
            except KeyError:
                pass
            target_repo = _resolve_run_repo(repo_name or None)
            if run_git(target_repo, "rev-parse", "--verify", f"refs/heads/{branch}").returncode != 0:
                raise HTTPException(
                    status_code=404,
                    detail=f"branch '{branch}' does not exist locally (already discarded or merged)",
                )
            del_res = run_git(target_repo, "branch", "-D", branch)
            if del_res.returncode != 0:
                raise HTTPException(status_code=409, detail=f"failed to delete branch {branch}: {del_res.stderr.strip()[:200]}")
            deleted = True

            apr_id = f"approval:discard-{uuid.uuid4().hex[:8]}"
            ont.put_object(
                OntologyObject(
                    "ApprovalAction",
                    apr_id,
                    {"action_type": "DiscardWorktree", "actor": actor, "approved": False, "reason": "discarded via Ops Console"},
                )
            )
            if ont.get_object(f"verdict:{task_id}") is not None:
                ont.put_link(OntologyLink("authorizes", apr_id, f"verdict:{task_id}"))
            _invalidate_ontology_cache()
            _append_run_ledger(
                {
                    "task_id": task_id,
                    "repo": target_repo.name,
                    "started_at": dt.datetime.now(dt.timezone.utc).isoformat(),
                    "outcome": "discarded",
                    "status": "discarded",
                    "branch": branch,
                    "branch_preserved": False,
                    "approval_id": apr_id,
                    "actor": actor,
                }
            )
            hub_store.append_audit(
                event_type="run_discarded",
                actor=actor,
                details={"task_id": task_id, "branch": branch, "deleted": deleted, "repo": target_repo.name},
            )
            return {
                "ok": True,
                "task_id": task_id,
                "status": "discarded",
                "branch": branch,
                "deleted": deleted,
                "actor": actor,
            }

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
