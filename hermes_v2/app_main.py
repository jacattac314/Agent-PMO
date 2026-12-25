"""Hermes Agent v2 — 3-Level Information Architecture, Structured Protocol, AEIL Checklists & Multi-Node API."""
from __future__ import annotations

import asyncio
import hmac
import json
import os
import queue
import socket
import threading
import time
import uuid
from contextlib import asynccontextmanager
from pathlib import Path

import httpx
from fastapi import FastAPI, HTTPException, Query, Request
from fastapi.responses import FileResponse, JSONResponse, StreamingResponse
from pydantic import BaseModel, Field

from chat_engine import (
    EXHAUSTED,
    agent_status,
    append_structured_message,
    approve_queued_operation,
    clear_history,
    deny_queued_operation,
    dispatch_turn,
    get_allowed_roots,
    list_allowed_projects,
    load_hermes_instructions,
    load_history,
    send_notification,
    upsert_project_card,
)
from events import EVENT_BUS
from imessage_diag import inspect_imessage_setup
from observability import backup_sqlite_db, collect_metrics, log_event, maybe_daily_backup
from permissions import load_execution_policy
from protocol import ExecutionMeta, MessageContent, StructuredMessage
from checklist import (
    add_checklist_items,
    delete_checklist_item,
    get_project_checklist,
    resolve_project_by_name,
    run_checklist_item,
    run_next_checklist_item,
    update_checklist_item,
)
from heartbeat import (
    HEARTBEAT_ENGINE,
    HEARTBEAT_SCHEDULER,
    add_approved_backlog_item,
    get_project_heartbeat_state,
    is_scheduler_enabled,
    resolve_heartbeat_approval,
    set_project_heartbeat_enabled,
    startup_heartbeat,
)
from readiness import evaluate_readiness
from registry import REGISTRY
from security import (
    SESSION_COOKIE_NAME,
    SESSION_TTL_SECONDS,
    HermesSecurityMiddleware,
    evaluate_request_auth,
    get_access_token,
    get_auth_mode,
    issue_session_cookie,
)
from storage import (
    DEFAULT_CONVERSATION_ID,
    append_goal_run_event,
    create_approval_record,
    create_conversation,
    create_goal_run_record,
    create_run_record,
    create_steering_comment,
    delete_conversation,
    get_approval_record,
    get_goal_run_record,
    get_proposal_record,
    get_run_record,
    list_approval_records,
    list_conversations,
    list_heartbeat_approvals,
    list_proposal_records,
    list_run_records,
    list_steering_comments,
    recover_interrupted_runs,
    rename_conversation,
    resolve_steering_comment,
    search_records,
    update_goal_run_record,
    update_run_record,
)
from uploads import resolve_upload_path, save_upload_base64, save_upload_bytes
from worktree_sandbox import approve_proposal, discard_proposal

BASE_DIR = Path(__file__).resolve().parent
STATIC_DIR = BASE_DIR / "static"
EVIDENCE_DIR = BASE_DIR / "evidence"
CONFIG_NODES_PATH = BASE_DIR / "config" / "nodes.json"


def _load_local_env() -> None:
    env_file = BASE_DIR / ".env"
    if env_file.exists():
        for raw_line in env_file.read_text(encoding="utf-8").splitlines():
            line = raw_line.strip()
            if not line or line.startswith("#") or "=" not in line:
                continue
            key, val = line.split("=", 1)
            key = key.strip()
            val = val.strip().strip('"').strip("'")
            os.environ.setdefault(key, val)
    if not os.environ.get("NODE_AUTH_TOKEN"):
        token_file = Path.home() / ".hermes_node_token"
        if token_file.exists():
            tok = token_file.read_text(encoding="utf-8").strip()
            if tok:
                os.environ["NODE_AUTH_TOKEN"] = tok


_load_local_env()

@asynccontextmanager
async def _lifespan(_app: FastAPI):
    recovered = recover_interrupted_runs()
    recovered_hb = startup_heartbeat()
    log_event(
        "service_startup",
        recovered_runs=recovered,
        recovered_heartbeat_runs=recovered_hb,
        heartbeat_scheduler_enabled=is_scheduler_enabled(),
    )
    threading.Thread(target=maybe_daily_backup, name="hermes-daily-backup", daemon=True).start()
    try:
        yield
    finally:
        HEARTBEAT_SCHEDULER.stop()


app = FastAPI(title="Hermes Agent v2", version="2.3.0", lifespan=_lifespan)
app.add_middleware(HermesSecurityMiddleware)

# Runtime handles (cancel events & subprocesses) for currently executing runs; durable state lives in SQLite WAL
_RUNS_LOCK = threading.Lock()
_ACTIVE_RUNS: dict[str, dict[str, object]] = {}


def _prune_old_runs() -> None:
    if len(_ACTIVE_RUNS) <= 60:
        return
    ordered = sorted(_ACTIVE_RUNS.items(), key=lambda kv: float(kv[1].get("started_at", 0)))
    for k, _ in ordered[:-40]:
        _ACTIVE_RUNS.pop(k, None)


class SendRequest(BaseModel):
    message: str = Field(..., min_length=1, max_length=8000)
    project: str | None = None
    agents: list[str] | None = None
    mode: str = Field(default="coordinate", pattern="^(coordinate|parallel|debate)$")
    timeout: int = Field(default=120, ge=5, le=600)
    conversation_id: str = Field(default=DEFAULT_CONVERSATION_ID, min_length=1, max_length=80)
    approved: bool = False
    isolate_worktree: bool = True
    attachments: list[dict[str, str]] | None = None
    node_id: str | None = Field(default=None, min_length=1, max_length=64)


class UploadBase64Request(BaseModel):
    filename: str = Field(..., min_length=1, max_length=160)
    content_type: str | None = None
    data_base64: str = Field(..., min_length=1)


class AuthLoginRequest(BaseModel):
    token: str = Field(..., min_length=1, max_length=512)


class BuildProjectRequest(BaseModel):
    spec: str = Field(..., min_length=1, max_length=8000)
    local_first: bool = True
    max_parallel: int = Field(default=2, ge=1, le=4)
    timeout: int = Field(default=120, ge=5, le=600)


class GoalClarifyRequest(BaseModel):
    goal: str = Field(..., min_length=1, max_length=4000)
    project: str | None = None


class GoalLaunchRequest(BaseModel):
    goal: str = Field(..., min_length=1, max_length=4000)
    goal_id: str | None = None
    project: str | None = None
    node_id: str | None = None
    answers: dict[str, str] = Field(default_factory=dict)
    skipped: bool = False
    local_first: bool = True
    max_parallel: int = Field(default=2, ge=1, le=4)


class SteerCommentRequest(BaseModel):
    comment: str = Field(..., min_length=1, max_length=2000)
    proposal_id: str | None = None
    task_id: str | None = None
    x_pct: float | None = Field(default=None, ge=0.0, le=100.0)
    y_pct: float | None = Field(default=None, ge=0.0, le=100.0)
    selector: str | None = Field(default=None, max_length=200)


class ConversationCreateRequest(BaseModel):
    title: str | None = Field(default=None, max_length=80)
    project_path: str | None = None


class ConversationUpdateRequest(BaseModel):
    title: str = Field(..., min_length=1, max_length=80)
    project_path: str | None = None


class ApprovalDecisionRequest(BaseModel):
    note: str = Field(default="", max_length=300)


class ApprovalCreateRequest(BaseModel):
    conversation_id: str = Field(default=DEFAULT_CONVERSATION_ID, min_length=1, max_length=80)
    project_path: str | None = None
    category: str = Field(default="imessage", pattern="^(imessage|external_comms|destructive|spending|system_settings)$")
    risk_reason: str = Field(..., min_length=1, max_length=300)
    summary: str = Field(..., min_length=1, max_length=400)
    operation_type: str = Field(default="chat_turn", pattern="^(chat_turn|imessage_notify)$")
    payload: dict[str, object] = Field(default_factory=dict)


class NotifyRequest(BaseModel):
    message: str = Field(..., min_length=1, max_length=1000)
    title: str = Field(default="Hermes Agent v2", max_length=120)
    imessage_to: str | None = None
    require_approval: bool = False
    conversation_id: str = Field(default=DEFAULT_CONVERSATION_ID, min_length=1, max_length=80)


class ChecklistCreateRequest(BaseModel):
    title: str | None = Field(default=None, max_length=400)
    items: list[str] | None = None
    agent: str = Field(default="auto")
    acceptance_criteria: str = Field(default="Verified execution output and independent audit pass.", max_length=600)


class ChecklistUpdateRequest(BaseModel):
    status: str | None = None
    title: str | None = Field(default=None, max_length=400)
    agent: str | None = None
    acceptance_criteria: str | None = Field(default=None, max_length=600)


class ChecklistRunRequest(BaseModel):
    timeout: int = Field(default=120, ge=5, le=600)
    max_iterations: int = Field(default=3, ge=1, le=5)


class HeartbeatToggleRequest(BaseModel):
    enabled: bool
    interval_seconds: int | None = Field(default=None, ge=60, le=86400)
    max_run_seconds: int | None = Field(default=None, ge=30, le=1800)
    max_retries: int | None = Field(default=None, ge=0, le=5)


class HeartbeatBacklogCreateRequest(BaseModel):
    title: str = Field(..., min_length=1, max_length=400)
    acceptance_criteria: str = Field(..., min_length=1, max_length=600)
    assigned_agent: str = Field(default="auto")
    reviewer_agent: str | None = None
    priority: int = Field(default=100, ge=1, le=1000)
    requires_review: bool = False
    safe: bool = True
    reversible: bool = True
    repeatable: bool = True
    action_kind: str = Field(default="implement", pattern="^(verify_only|implement|risky)$")
    allowed_paths: list[str] | None = None
    dependencies: list[str] | None = None
    item_id: str | None = None


def load_nodes() -> list[dict]:
    if not CONFIG_NODES_PATH.exists():
        return []
    try:
        data = json.loads(CONFIG_NODES_PATH.read_text(encoding="utf-8"))
        return data.get("nodes", [])
    except Exception:  # noqa: BLE001
        return []


@app.get("/", include_in_schema=False)
@app.get("/chat", include_in_schema=False)
def chat_ui() -> FileResponse:
    return FileResponse(
        STATIC_DIR / "index.html",
        media_type="text/html",
        headers={
            "Cache-Control": "no-store, no-cache, must-revalidate, max-age=0",
            "Pragma": "no-cache",
        },
    )


@app.get("/home", include_in_schema=False)
def home_landing() -> FileResponse:
    home_file = STATIC_DIR / "home.html"
    if not home_file.is_file():
        raise HTTPException(status_code=404, detail="Home landing page not found.")
    return FileResponse(home_file, media_type="text/html", headers={"Cache-Control": "no-store"})


@app.get("/static/{asset_path:path}", include_in_schema=False)
def static_assets(asset_path: str) -> FileResponse:
    base = STATIC_DIR.resolve()
    target = (base / asset_path).resolve()
    try:
        target.relative_to(base)
    except ValueError as exc:
        raise HTTPException(status_code=403, detail="Invalid static asset path.") from exc
    if not target.is_file():
        raise HTTPException(status_code=404, detail="Static asset not found.")
    return FileResponse(target, headers={"Cache-Control": "no-store"})


@app.get("/manifest.webmanifest", include_in_schema=False)
def manifest() -> JSONResponse:
    return JSONResponse(
        content={
            "name": "Hermes",
            "short_name": "Hermes",
            "start_url": "/home",
            "display": "standalone",
            "background_color": "#0B0C0E",
            "theme_color": "#00F590",
            "description": "Apple-native Hermes central orchestrator and project workspace.",
            "icons": [
                {"src": "/static/apple-touch-icon.png", "sizes": "180x180", "type": "image/png"},
                {"src": "/static/icon.svg", "sizes": "any", "type": "image/svg+xml"},
            ],
        },
        media_type="application/manifest+json",
    )


@app.get("/preview/{project_name}/", include_in_schema=False)
@app.get("/preview/{project_name}/{asset_path:path}", include_in_schema=False)
def live_project_preview(
    project_name: str,
    asset_path: str = "index.html",
    proposal_id: str | None = Query(default=None),
) -> FileResponse:
    """Serve static preview files for any project or staged worktree inside ALLOWED_PROJECT_ROOTS."""
    try:
        project_dir = resolve_project_by_name(project_name)
    except PermissionError as exc:
        raise HTTPException(status_code=403, detail=exc if isinstance(exc, str) else str(exc)) from exc
    except FileNotFoundError as exc:
        raise HTTPException(status_code=404, detail=str(exc)) from exc

    serve_root = project_dir
    if proposal_id:
        prop = get_proposal_record(proposal_id)
        if not prop:
            raise HTTPException(status_code=404, detail=f"Proposal not found: {proposal_id}")
        wt_path = Path(str(prop.get("worktree_path") or "")).resolve()
        if not wt_path.is_dir():
            raise HTTPException(status_code=404, detail="Worktree preview directory no longer exists.")
        serve_root = wt_path

    rel = asset_path.strip("/") or "index.html"
    target = (serve_root / rel).resolve()
    if target.is_dir():
        target = (target / "index.html").resolve()
    try:
        target.relative_to(serve_root.resolve())
    except ValueError as exc:
        raise HTTPException(status_code=403, detail="Preview path escapes project directory.") from exc
    allowed = {".html", ".htm", ".css", ".js", ".mjs", ".png", ".jpg", ".jpeg",
               ".webp", ".svg", ".gif", ".ico", ".woff", ".woff2", ".ttf", ".avif",
               ".mp3", ".mp4", ".webm", ".wav", ".ogg", ".wasm", ".webmanifest"}
    if target.suffix.lower() not in allowed or any(
        part.startswith(".") for part in target.relative_to(serve_root.resolve()).parts
    ):
        raise HTTPException(status_code=403, detail="Preview limited to static web assets.")
    if not target.is_file():
        raise HTTPException(status_code=404, detail=f"Preview file not found: {rel}")
    return FileResponse(target, headers={"Cache-Control": "no-store"})


@app.get("/evidence/{asset_path:path}", include_in_schema=False)
def evidence_asset(asset_path: str) -> FileResponse:
    target = (EVIDENCE_DIR / asset_path).resolve()
    try:
        target.relative_to(EVIDENCE_DIR.resolve())
    except ValueError as exc:
        raise HTTPException(status_code=403, detail="Invalid evidence path.") from exc
    if not target.is_file():
        raise HTTPException(status_code=404, detail="Evidence asset not found.")
    return FileResponse(target)


@app.get("/hermes/readiness")
def hermes_readiness() -> dict[str, object]:
    return evaluate_readiness()


@app.get("/hermes/instructions")
def hermes_instructions() -> dict[str, str]:
    return {"instructions": load_hermes_instructions()}


@app.get("/hermes/registry")
def hermes_registry() -> dict[str, object]:
    return {"agents": agent_status()}


@app.get("/auth/status")
def auth_status(request: Request) -> dict[str, object]:
    st = evaluate_request_auth(request)
    return {**st, "token_configured": bool(get_access_token())}


@app.post("/auth/login")
def auth_login(payload: AuthLoginRequest, request: Request) -> JSONResponse:
    expected = get_access_token()
    if not expected:
        raise HTTPException(status_code=503, detail="No access token configured on server.")
    if not hmac.compare_digest(payload.token.strip(), expected):
        raise HTTPException(status_code=401, detail="Invalid access token.")
    cookie_val = issue_session_cookie(expected)
    is_https = (request.headers.get("x-forwarded-proto") or request.url.scheme).lower() == "https"
    resp = JSONResponse({"ok": True, "authenticated": True, "method": "session"})
    resp.set_cookie(
        key=SESSION_COOKIE_NAME,
        value=cookie_val,
        max_age=SESSION_TTL_SECONDS,
        httponly=True,
        samesite="strict",
        secure=is_https,
        path="/",
    )
    return resp


@app.post("/auth/logout")
def auth_logout() -> JSONResponse:
    resp = JSONResponse({"ok": True, "authenticated": False})
    resp.delete_cookie(key=SESSION_COOKIE_NAME, path="/")
    return resp


@app.get("/demo", include_in_schema=False)
def hermes_demo_page() -> FileResponse:
    demo_file = BASE_DIR / "docs" / "what-hermes-does.html"
    if not demo_file.is_file():
        raise HTTPException(status_code=404, detail="Interactive Hermes demo page not found.")
    return FileResponse(
        demo_file,
        media_type="text/html",
        headers={"Cache-Control": "no-store"},
    )


@app.get("/ops/metrics")
def ops_metrics() -> dict[str, object]:
    return collect_metrics()


@app.get("/ops/permissions")
def ops_permissions() -> dict[str, object]:
    return {
        "policy": load_execution_policy(),
        "allowed_project_roots": [str(r) for r in get_allowed_roots()],
    }


@app.get("/ops/imessage-diagnostics")
def ops_imessage_diagnostics() -> dict[str, object]:
    return inspect_imessage_setup()


@app.post("/ops/backup")
def ops_backup(keep: int = 7) -> dict[str, object]:
    return backup_sqlite_db(keep=max(1, min(keep, 30)))


@app.post("/chat/upload")
async def chat_upload(request: Request) -> dict[str, object]:
    """Upload a photo/screenshot or document (JSON base64 or raw binary with X-Filename header)."""
    ct = (request.headers.get("content-type") or "").lower()
    try:
        if "application/json" in ct:
            body = await request.json()
            req = UploadBase64Request.model_validate(body)
            att = save_upload_base64(req.data_base64, req.filename, content_type=req.content_type)
        else:
            raw_bytes = await request.body()
            fname = request.headers.get("x-filename") or "upload"
            att = save_upload_bytes(raw_bytes, fname, content_type=ct or None)
    except ValueError as exc:
        raise HTTPException(status_code=400, detail=str(exc)) from exc
    except Exception as exc:  # noqa: BLE001
        raise HTTPException(status_code=400, detail=f"Invalid upload: {exc}") from exc
    log_event("file_uploaded", file_id=att["id"], type=att["type"], size=att["size"])
    return {"attachment": {k: v for k, v in att.items() if k != "path"}}


@app.get("/uploads/{file_id}", include_in_schema=False)
def serve_upload(file_id: str) -> FileResponse:
    try:
        target = resolve_upload_path(file_id)
    except ValueError as exc:
        raise HTTPException(status_code=400, detail=str(exc)) from exc
    except FileNotFoundError as exc:
        raise HTTPException(status_code=404, detail=str(exc)) from exc
    return FileResponse(
        target,
        headers={
            "Cache-Control": "private, max-age=86400",
            "Content-Security-Policy": "default-src 'none'; sandbox;",
            "X-Content-Type-Options": "nosniff",
        },
    )


@app.get("/chat/events")
async def chat_events_stream(request: Request) -> StreamingResponse:
    """Global Server-Sent Events pub/sub channel for live Mac <-> iPhone sync."""
    sub_q = EVENT_BUS.subscribe()

    async def _gen():
        last_ping = time.monotonic()
        try:
            yield f"event: connected\ndata: {json.dumps({'ok': True})}\n\n"
            while True:
                if await request.is_disconnected():
                    return
                drained = False
                while True:
                    try:
                        evt = sub_q.get_nowait()
                        drained = True
                        yield f"event: {evt['type']}\ndata: {json.dumps(evt['data'])}\n\n"
                    except queue.Empty:
                        break
                now_m = time.monotonic()
                if not drained and (now_m - last_ping) >= 15.0:
                    last_ping = now_m
                    yield ": keepalive\n\n"
                await asyncio.sleep(0.12)
        finally:
            EVENT_BUS.unsubscribe(sub_q)

    return StreamingResponse(
        _gen(),
        media_type="text/event-stream",
        headers={"Cache-Control": "no-cache", "X-Accel-Buffering": "no"},
    )


@app.get("/chat/health")
def chat_health() -> dict[str, object]:
    history = load_history(limit=200)
    convs = list_conversations(limit=100)
    pending_props = list_proposal_records(status="pending", limit=20)
    pending_approvals = list_approval_records(status="pending", limit=50)
    obs = collect_metrics()
    agents_map = agent_status()
    for name, meta in agents_map.items():
        am = obs["agents"].get(name)
        if am:
            meta["calls"] = am["calls"]
            meta["success_rate"] = am["success_rate"]
            if am["avg_latency_ms"] is not None:
                meta["avg_latency_ms"] = am["avg_latency_ms"]
    projects = []
    for p in list_allowed_projects():
        has_preview = (Path(p["path"]) / "index.html").is_file()
        projects.append({**p, "has_preview": has_preview, "preview_url": f"/preview/{p['name']}/" if has_preview else None})
    return {
        "status": "ok",
        "service": "hermes-agent-v2",
        "storage": "sqlite-wal",
        "auth_mode": get_auth_mode(),
        "host": socket.gethostname(),
        "agents": agents_map,
        "allowed_project_roots": [str(r) for r in get_allowed_roots()],
        "projects": projects,
        "nodes": load_nodes(),
        "node_auth_configured": bool(os.environ.get("NODE_AUTH_TOKEN")),
        "ntfy_configured": bool(os.environ.get("NTFY_TOPIC_URL", "").strip()),
        "history_count": len(history),
        "conversations_count": len(convs),
        "pending_proposals": len(pending_props),
        "pending_approvals": len(pending_approvals),
        "backups_count": obs["backups"]["count"],
    }


@app.get("/chat/conversations")
def chat_conversations_list(limit: int = 50) -> dict[str, object]:
    return {"conversations": list_conversations(limit=limit)}


@app.post("/chat/conversations")
def chat_conversations_create(payload: ConversationCreateRequest | None = None) -> dict[str, object]:
    title = payload.title if payload else None
    project_path = payload.project_path if payload else None
    conv = create_conversation(title=title, project_path=project_path)
    return {"conversation": conv}


@app.patch("/chat/conversations/{conversation_id}")
def chat_conversations_rename(conversation_id: str, payload: ConversationUpdateRequest) -> dict[str, object]:
    try:
        conv = rename_conversation(conversation_id, payload.title, project_path=payload.project_path)
        return {"conversation": conv}
    except KeyError as exc:
        raise HTTPException(status_code=404, detail=str(exc)) from exc
    except ValueError as exc:
        raise HTTPException(status_code=400, detail=str(exc)) from exc


@app.delete("/chat/conversations/{conversation_id}")
def chat_conversations_delete(conversation_id: str) -> dict[str, object]:
    try:
        return delete_conversation(conversation_id)
    except KeyError as exc:
        raise HTTPException(status_code=404, detail=str(exc)) from exc


@app.get("/search")
def search_transcripts_and_checklists(
    q: str = Query(..., min_length=1, max_length=200),
    project: str | None = Query(default=None),
    limit: int = Query(default=20, ge=1, le=100),
) -> dict[str, object]:
    from checklist import _read_store as load_all_checklists

    return search_records(
        q,
        project_id=project,
        limit=limit,
        checklist_store=load_all_checklists(),
    )


@app.get("/chat/history")
def chat_history(limit: int = 100, conversation_id: str = DEFAULT_CONVERSATION_ID) -> dict[str, object]:
    return {"conversation_id": conversation_id, "messages": load_history(limit=max(1, min(limit, 500)), conversation_id=conversation_id)}


@app.delete("/chat/history")
def chat_clear(conversation_id: str = DEFAULT_CONVERSATION_ID) -> dict[str, object]:
    clear_history(conversation_id=conversation_id)
    EXHAUSTED.clear()
    REGISTRY.reset_runtime_limits()
    return {"ok": True, "conversation_id": conversation_id}


@app.get("/approvals")
def approvals_list(
    status: str | None = None,
    conversation_id: str | None = None,
    limit: int = 50,
) -> dict[str, object]:
    return {"approvals": list_approval_records(status=status, conversation_id=conversation_id, limit=limit)}


@app.post("/approvals")
def approvals_create(payload: ApprovalCreateRequest) -> dict[str, object]:
    rec = create_approval_record(
        conversation_id=payload.conversation_id,
        project_path=payload.project_path,
        category=payload.category,
        risk_reason=payload.risk_reason,
        summary=payload.summary,
        operation_type=payload.operation_type,
        payload=dict(payload.payload),
    )
    return {"approval": rec}


@app.get("/approvals/{approval_id}")
def approvals_get(approval_id: str) -> dict[str, object]:
    rec = get_approval_record(approval_id)
    if not rec:
        raise HTTPException(status_code=404, detail="Approval not found.")
    return {"approval": rec}


@app.post("/approvals/{approval_id}/approve")
def approvals_approve(approval_id: str, payload: ApprovalDecisionRequest | None = None) -> dict[str, object]:
    note = payload.note if payload else "Approved by operator in Hermes chat"
    try:
        return approve_queued_operation(approval_id, decision_note=note or "Approved by operator")
    except KeyError as exc:
        raise HTTPException(status_code=404, detail=str(exc)) from exc
    except ValueError as exc:
        raise HTTPException(status_code=409, detail=str(exc)) from exc


@app.post("/approvals/{approval_id}/deny")
def approvals_deny(approval_id: str, payload: ApprovalDecisionRequest | None = None) -> dict[str, object]:
    note = payload.note if payload else "Denied by operator in Hermes chat"
    try:
        return deny_queued_operation(approval_id, decision_note=note or "Denied by operator")
    except KeyError as exc:
        raise HTTPException(status_code=404, detail=str(exc)) from exc
    except ValueError as exc:
        raise HTTPException(status_code=409, detail=str(exc)) from exc


@app.get("/proposals")
def proposals_list(status: str | None = None, limit: int = 30) -> dict[str, object]:
    return {"proposals": list_proposal_records(status=status, limit=limit)}


@app.get("/proposals/{proposal_id}")
def proposals_get(proposal_id: str) -> dict[str, object]:
    prop = get_proposal_record(proposal_id)
    if not prop:
        raise HTTPException(status_code=404, detail="Proposal not found.")
    return {"proposal": prop}


@app.post("/proposals/{proposal_id}/approve")
def proposals_approve(proposal_id: str) -> dict[str, object]:
    try:
        prop = approve_proposal(proposal_id)
    except KeyError as exc:
        raise HTTPException(status_code=404, detail=str(exc)) from exc
    except ValueError as exc:
        raise HTTPException(status_code=400, detail=str(exc)) from exc
    except FileNotFoundError as exc:
        raise HTTPException(status_code=404, detail=str(exc)) from exc
    except RuntimeError as exc:
        raise HTTPException(status_code=409, detail=str(exc)) from exc

    msg = append_structured_message(
        StructuredMessage(
            conversation_id=prop["conversation_id"],
            project_id=prop["project_path"],
            sender="hermes",
            message_type="response",
            content=MessageContent(
                summary=f"Merged isolated changes into **{prop['project_name']}** (commit `{prop['merge_commit']}`) and cleaned up the temporary worktree."
            ),
            execution=ExecutionMeta(
                status="verified",
                evidence=[{"agent": "git-sandbox", "ok": True, "summary": f"Merged {prop['branch_name']} -> {prop['merge_commit']}"}],
            ),
        )
    )
    return {"proposal": prop, "message": msg}


@app.post("/proposals/{proposal_id}/discard")
def proposals_discard(proposal_id: str) -> dict[str, object]:
    try:
        prop = discard_proposal(proposal_id)
    except KeyError as exc:
        raise HTTPException(status_code=404, detail=str(exc)) from exc
    except ValueError as exc:
        raise HTTPException(status_code=400, detail=str(exc)) from exc

    msg = append_structured_message(
        StructuredMessage(
            conversation_id=prop["conversation_id"],
            project_id=prop["project_path"],
            sender="hermes",
            message_type="response",
            content=MessageContent(
                summary=f"Discarded isolated changes on `{prop['branch_name']}`. Your **{prop['project_name']}** working tree remains untouched."
            ),
            execution=ExecutionMeta(status="completed"),
        )
    )
    return {"proposal": prop, "message": msg}


@app.post("/projects/practice/start")
def start_practice_project(conversation_id: str = DEFAULT_CONVERSATION_ID) -> dict[str, object]:
    """Run the disposable AEIL Task Tracker practice demo and publish its live project card into chat."""
    import subprocess as _sp

    intro = append_structured_message(
        StructuredMessage(
            conversation_id=conversation_id,
            sender="hermes",
            message_type="response",
            content=MessageContent(
                summary="I'll build a small task tracker to demonstrate how the agents plan, build, test, and review a project together."
            ),
            execution=ExecutionMeta(status="executing"),
        )
    )
    proc = _sp.run(
        [str(BASE_DIR / ".venv" / "bin" / "python"), str(BASE_DIR / "scripts" / "run_practice_demo.py")],
        capture_output=True,
        text=True,
        timeout=60,
    )
    ev_file = EVIDENCE_DIR / "redesign" / "practice_demo_evidence.json"
    if proc.returncode != 0 or not ev_file.is_file():
        raise HTTPException(status_code=500, detail="Practice project demo failed to complete.")
    report = json.loads(ev_file.read_text(encoding="utf-8"))
    steps = report.get("steps", [])
    prog = report.get("final_progress", {})
    card = upsert_project_card(
        project_id=report.get("sandbox_path", "/tmp/hermes_practice_sandbox/practice-task-tracker"),
        title="Practice Project — Task Tracker",
        summary="Built, tested (caught and fixed 1 failing test), failed over around unavailable Claude, and independently verified 5 of 5 tasks.",
        progress=int(prog.get("percent", 100)),
        status="verified",
        tasks=[
            {"id": f"p{s['step']}", "title": s["title"], "status": s["status"], "iterations": s["iterations"]}
            for s in steps
        ],
        agents=[{"agent": "gemini", "role": "Requirements & review"}, {"agent": "codex", "role": "Architecture (failover), build & pytest"}],
        evidence=[ev for s in steps for ev in s.get("evidence", [])][-8:],
        milestone="Independently verified",
        conversation_id=conversation_id,
    )
    return {"messages": [intro, card], "report": report}


@app.post("/chat/runs")
def chat_run_start(payload: SendRequest) -> dict[str, object]:
    """Start a cancelable async turn persisted in SQLite WAL with live milestone stream."""
    run_id = f"run_{uuid.uuid4().hex[:12]}"
    started = time.time()
    cancel_ev = threading.Event()
    procs: list[object] = []
    conv_id = payload.conversation_id or DEFAULT_CONVERSATION_ID
    milestones: list[dict[str, object]] = [
        {"stage": "Starting…", "detail": "", "agent": None, "kind": "plan", "status": "running", "elapsed_s": 0.0}
    ]
    create_run_record(
        run_id,
        conversation_id=conv_id,
        message=payload.message,
        project=payload.project,
        started_at=started,
        milestone="Starting…",
    )
    entry: dict[str, object] = {
        "run_id": run_id,
        "conversation_id": conv_id,
        "status": "running",
        "started_at": started,
        "finished_at": None,
        "milestone": "Starting…",
        "milestones": milestones,
        "partials": {},
        "cancel_event": cancel_ev,
        "procs": procs,
        "result": None,
        "error": None,
    }
    with _RUNS_LOCK:
        _prune_old_runs()
        _ACTIVE_RUNS[run_id] = entry

    def _record_step(step: dict[str, object]) -> None:
        stage = str(step.get("stage") or "").strip()
        if not stage:
            return
        detail = str(step.get("detail") or "").strip()
        status = str(step.get("status") or "running")
        with _RUNS_LOCK:
            el = round(time.time() - started, 1)
            ms_list: list[dict[str, object]] = entry["milestones"]  # type: ignore[assignment]
            # Replace the initial generic "Starting…" placeholder once real work begins
            if len(ms_list) == 1 and ms_list[0].get("stage") == "Starting…":
                ms_list[0]["status"] = "done"
            if status == "running":
                for prev in ms_list:
                    if prev.get("status") == "running":
                        prev["status"] = "done"
            entry["milestone"] = stage
            ms_list.append(
                {
                    "stage": stage,
                    "detail": detail,
                    "agent": step.get("agent"),
                    "kind": str(step.get("kind") or "plan"),
                    "status": status,
                    "elapsed_s": el,
                }
            )
            ms_copy = list(ms_list)
        update_run_record(run_id, milestone=stage, milestones=ms_copy)

    def _record_milestone(stage: str) -> None:
        _record_step({"stage": stage, "detail": "", "agent": None, "kind": "plan", "status": "running"})

    def _record_chunk(agent_name: str, text: str) -> None:
        with _RUNS_LOCK:
            partials = entry.get("partials")
            if isinstance(partials, dict):
                partials[agent_name] = text[-12000:]

    def _track_proc(proc: object) -> None:
        with _RUNS_LOCK:
            procs.append(proc)

    def _worker() -> None:
        try:
            if "practice project" in payload.message.lower() and not payload.message.strip().startswith("@"):
                _record_milestone("Running practice project sandbox")
                append_structured_message(
                    StructuredMessage(
                        conversation_id=conv_id,
                        sender="user",
                        message_type="user",
                        content=MessageContent(summary=payload.message.strip()),
                    )
                )
                res = start_practice_project(conversation_id=conv_id)
                result: dict[str, object] = {"mode": "practice_project", "conversation_id": conv_id, "messages": res["messages"], "replies": []}
            else:
                result = dispatch_turn(
                    raw=payload.message,
                    project=payload.project,
                    timeout=payload.timeout,
                    explicit_agents=payload.agents,
                    mode=payload.mode,
                    on_milestone=_record_milestone,
                    on_step=_record_step,
                    cancel_event=cancel_ev,
                    on_process=_track_proc,
                    on_chunk=_record_chunk,
                    conversation_id=conv_id,
                    approved=payload.approved,
                    isolate_worktree=payload.isolate_worktree,
                    attachments=payload.attachments,
                )
            elapsed = time.time() - started
            fin = time.time()
            with _RUNS_LOCK:
                if cancel_ev.is_set():
                    entry["status"] = "cancelled"
                    entry["milestone"] = "Cancelled"
                else:
                    entry["status"] = "completed"
                    entry["milestone"] = "Completed"
                    entry["result"] = result
                entry["finished_at"] = fin
                final_status = str(entry["status"])
                final_milestone = str(entry["milestone"])
                ms_copy = list(entry["milestones"])  # type: ignore[arg-type]
            update_run_record(
                run_id,
                status=final_status,
                milestone=final_milestone,
                milestones=ms_copy,
                result=None if final_status == "cancelled" else result,
                finished_at=fin,
            )
            # Feature #3: Auto-send ntfy push on long runs (>= 10s) when NTFY_TOPIC_URL is configured
            if not cancel_ev.is_set() and elapsed >= 10.0 and os.environ.get("NTFY_TOPIC_URL", "").strip():
                summary = (result.get("consolidated") or {}).get("text", "Hermes finished your task.")  # type: ignore[union-attr]
                send_notification(
                    message=str(summary)[:240],
                    title="Hermes Completed",
                    click_url="https://jacks-mac-studio.tail653cf4.ts.net:8443",
                )
        except Exception as exc:  # noqa: BLE001
            fin = time.time()
            with _RUNS_LOCK:
                entry["status"] = "cancelled" if cancel_ev.is_set() else "failed"
                entry["error"] = str(exc)
                entry["milestone"] = "Cancelled" if cancel_ev.is_set() else "Failed"
                entry["finished_at"] = fin
                final_status = str(entry["status"])
                final_milestone = str(entry["milestone"])
                ms_copy = list(entry["milestones"])  # type: ignore[arg-type]
            update_run_record(
                run_id,
                status=final_status,
                milestone=final_milestone,
                milestones=ms_copy,
                error=str(exc),
                finished_at=fin,
            )

    threading.Thread(target=_worker, name=f"hermes-{run_id}", daemon=True).start()
    return {"run_id": run_id, "conversation_id": conv_id, "status": "running", "milestone": "Starting…"}


def _serialize_run(entry: dict[str, object]) -> dict[str, object]:
    elapsed = round((float(entry["finished_at"] or time.time()) - float(entry["started_at"])), 2)
    partials = entry.get("partials")
    return {
        "run_id": entry["run_id"],
        "conversation_id": entry.get("conversation_id", DEFAULT_CONVERSATION_ID),
        "status": entry["status"],
        "elapsed_s": elapsed,
        "milestone": entry.get("milestone", ""),
        "milestones": entry.get("milestones", []),
        "partials": dict(partials) if isinstance(partials, dict) else {},
        "result": entry["result"],
        "error": entry["error"],
    }


@app.get("/chat/runs")
def chat_runs_list(
    status: str | None = None,
    conversation_id: str | None = None,
    limit: int = 20,
) -> dict[str, object]:
    return {"runs": list_run_records(status=status, conversation_id=conversation_id, limit=limit)}


@app.get("/chat/runs/{run_id}")
def chat_run_status(run_id: str) -> dict[str, object]:
    with _RUNS_LOCK:
        entry = _ACTIVE_RUNS.get(run_id)
        if entry:
            return _serialize_run(entry)
    stored = get_run_record(run_id)
    if not stored:
        raise HTTPException(status_code=404, detail="Run not found.")
    return stored


@app.post("/chat/runs/{run_id}/cancel")
def chat_run_cancel(run_id: str) -> dict[str, object]:
    """Immediately cancel a running async turn and terminate its active subprocesses (Feature #3)."""
    with _RUNS_LOCK:
        entry = _ACTIVE_RUNS.get(run_id)
        if entry:
            cancel_ev = entry.get("cancel_event")
            if isinstance(cancel_ev, threading.Event):
                cancel_ev.set()
            for proc in list(entry.get("procs") or []):  # type: ignore[arg-type]
                try:
                    if getattr(proc, "poll", lambda: 0)() is None:
                        proc.terminate()
                except Exception:  # noqa: BLE001
                    pass
            if entry["status"] == "running":
                fin = time.time()
                entry["status"] = "cancelled"
                entry["milestone"] = "Cancelled"
                entry["finished_at"] = fin
                update_run_record(run_id, status="cancelled", milestone="Cancelled", finished_at=fin)
            return _serialize_run(entry)
    stored = get_run_record(run_id)
    if not stored:
        raise HTTPException(status_code=404, detail="Run not found.")
    if stored["status"] == "running":
        update_run_record(run_id, status="cancelled", milestone="Cancelled", finished_at=time.time())
        stored = get_run_record(run_id) or stored
    return stored


@app.get("/chat/runs/{run_id}/stream")
async def chat_run_stream(run_id: str, request: Request) -> StreamingResponse:
    """Server-Sent Events live token/chunk & milestone stream for an active run."""
    with _RUNS_LOCK:
        exists_mem = run_id in _ACTIVE_RUNS
    if not exists_mem and not get_run_record(run_id):
        raise HTTPException(status_code=404, detail="Run not found.")

    async def _event_gen():
        last_milestone_key = ""
        last_partials: dict[str, str] = {}
        while True:
            if await request.is_disconnected():
                return
            with _RUNS_LOCK:
                entry = _ACTIVE_RUNS.get(run_id)
                snap = _serialize_run(entry) if entry else None
            if snap is None:
                snap = get_run_record(run_id)
            if not snap:
                yield f"event: done\ndata: {json.dumps({'status': 'not_found'})}\n\n"
                return

            # Emit incremental live token/text chunks as soon as any agent prints output
            partials = snap.get("partials") or {}
            if isinstance(partials, dict):
                for ag, txt in partials.items():
                    if txt and last_partials.get(ag) != txt:
                        last_partials[ag] = txt
                        yield f"event: chunk\ndata: {json.dumps({'agent': ag, 'text': txt, 'run_id': run_id})}\n\n"

            if snap["status"] != "running":
                yield f"event: done\ndata: {json.dumps(snap)}\n\n"
                return

            ms_list = snap.get("milestones") or []
            last_st = ms_list[-1] if ms_list else {}
            ms_key = f"{snap.get('milestone')}:{len(ms_list)}:{last_st.get('status')}:{last_st.get('detail')}"
            if ms_key != last_milestone_key:
                last_milestone_key = ms_key
                yield f"event: milestone\ndata: {json.dumps(snap)}\n\n"
            await asyncio.sleep(0.1)

    return StreamingResponse(
        _event_gen(),
        media_type="text/event-stream",
        headers={"Cache-Control": "no-cache", "X-Accel-Buffering": "no"},
    )


def _forward_turn_to_node(node_id: str, payload: SendRequest) -> dict[str, object]:
    """Forward a /chat/send turn to a registered remote worker node."""
    nodes = {n["id"]: n for n in load_nodes()}
    node = nodes.get(node_id)
    if node is None:
        raise HTTPException(status_code=404, detail=f"Unknown node: {node_id}")
    if node.get("local"):
        res = dispatch_turn(
            raw=payload.message,
            project=payload.project,
            timeout=payload.timeout,
            explicit_agents=payload.agents,
            mode=payload.mode,
            conversation_id=payload.conversation_id or DEFAULT_CONVERSATION_ID,
            approved=payload.approved,
            isolate_worktree=payload.isolate_worktree,
            attachments=payload.attachments,
        )
        res["node_id"] = node_id
        return res

    token = os.environ.get("NODE_AUTH_TOKEN", "").strip()
    if not token:
        raise HTTPException(status_code=503, detail="NODE_AUTH_TOKEN is not configured on the hub.")

    target_url = f"{node['url'].rstrip('/')}/chat/send"
    body = {
        "message": payload.message,
        "project": payload.project,
        "timeout": payload.timeout,
    }
    try:
        resp = httpx.post(
            target_url,
            headers={"Authorization": f"Bearer {token}"},
            json=body,
            timeout=float(payload.timeout) + 5.0,
        )
    except httpx.RequestError as exc:
        raise HTTPException(status_code=503, detail=f"Worker node '{node_id}' unreachable: {exc}") from exc

    if resp.status_code >= 400:
        detail = resp.text[:200]
        try:
            detail = resp.json().get("detail", detail)
        except Exception:
            pass
        status = resp.status_code if resp.status_code in {400, 401, 403, 404, 503} else 502
        raise HTTPException(status_code=status, detail=detail)

    data = resp.json()
    data["node_id"] = node_id
    return data


@app.post("/chat/send")
def chat_send(payload: SendRequest) -> dict[str, object]:
    conv_id = payload.conversation_id or DEFAULT_CONVERSATION_ID
    if payload.node_id:
        try:
            return _forward_turn_to_node(payload.node_id, payload)
        except PermissionError as exc:
            raise HTTPException(status_code=403, detail=str(exc)) from exc
        except ValueError as exc:
            raise HTTPException(status_code=400, detail=str(exc)) from exc
        except RuntimeError as exc:
            raise HTTPException(status_code=503, detail=str(exc)) from exc
    if "practice project" in payload.message.lower() and not payload.message.strip().startswith("@"):
        append_structured_message(
            StructuredMessage(
                conversation_id=conv_id,
                sender="user",
                message_type="user",
                content=MessageContent(summary=payload.message.strip()),
            )
        )
        res = start_practice_project(conversation_id=conv_id)
        return {"mode": "practice_project", "conversation_id": conv_id, "messages": res["messages"], "replies": []}
    try:
        return dispatch_turn(
            raw=payload.message,
            project=payload.project,
            timeout=payload.timeout,
            explicit_agents=payload.agents,
            mode=payload.mode,
            conversation_id=conv_id,
            approved=payload.approved,
            isolate_worktree=payload.isolate_worktree,
            attachments=payload.attachments,
        )
    except PermissionError as exc:
        raise HTTPException(status_code=403, detail=str(exc)) from exc
    except ValueError as exc:
        raise HTTPException(status_code=400, detail=str(exc)) from exc
    except RuntimeError as exc:
        raise HTTPException(status_code=503, detail=str(exc)) from exc


@app.post("/chat/voice")
async def chat_voice(
    request: Request,
    project: str | None = Query(default=None),
    timeout: int = Query(default=120, ge=5, le=600),
    conversation_id: str = Query(default=DEFAULT_CONVERSATION_ID),
) -> dict[str, object]:
    """Transcribe local audio via mlx-whisper and route through dispatch_turn()."""
    from voice import transcribe_audio_bytes

    raw_bytes = await request.body()
    filename = request.headers.get("x-filename") or "voice.webm"
    try:
        tx = transcribe_audio_bytes(raw_bytes, filename=filename)
        result = dispatch_turn(
            raw=tx["transcript"],
            project=project,
            timeout=timeout,
            conversation_id=conversation_id,
        )
        result["voice"] = tx
        return result
    except ValueError as exc:
        raise HTTPException(status_code=400, detail=str(exc)) from exc
    except PermissionError as exc:
        raise HTTPException(status_code=403, detail=str(exc)) from exc
    except RuntimeError as exc:
        raise HTTPException(status_code=503, detail=str(exc)) from exc


@app.post("/chat/notify")
def chat_notify(payload: NotifyRequest) -> dict[str, object]:
    if payload.require_approval and payload.imessage_to:
        rec = create_approval_record(
            conversation_id=payload.conversation_id,
            project_path=None,
            category="imessage",
            risk_reason=f"sending an iMessage to {payload.imessage_to}",
            summary=f"Send iMessage to {payload.imessage_to}: {payload.message[:160]}",
            operation_type="imessage_notify",
            payload={
                "message": payload.message,
                "title": payload.title,
                "imessage_to": payload.imessage_to,
            },
        )
        return {"ok": True, "approval_required": True, "approval": rec}
    return send_notification(
        message=payload.message,
        title=payload.title,
        imessage_to=payload.imessage_to,
    )


@app.get("/projects/{project_name}/checklist")
def project_checklist_get(project_name: str) -> dict[str, object]:
    try:
        return get_project_checklist(project_name)
    except PermissionError as exc:
        raise HTTPException(status_code=403, detail=str(exc)) from exc
    except FileNotFoundError as exc:
        raise HTTPException(status_code=404, detail=str(exc)) from exc


@app.post("/projects/{project_name}/checklist")
def project_checklist_add(project_name: str, payload: ChecklistCreateRequest) -> dict[str, object]:
    titles: list[str] = []
    if payload.title:
        titles.append(payload.title)
    if payload.items:
        titles.extend(payload.items)
    try:
        return add_checklist_items(
            project_name,
            titles,
            agent=payload.agent,
            acceptance_criteria=payload.acceptance_criteria,
        )
    except PermissionError as exc:
        raise HTTPException(status_code=403, detail=str(exc)) from exc
    except FileNotFoundError as exc:
        raise HTTPException(status_code=404, detail=str(exc)) from exc
    except ValueError as exc:
        raise HTTPException(status_code=400, detail=str(exc)) from exc


@app.patch("/projects/{project_name}/checklist/{item_id}")
def project_checklist_patch(
    project_name: str,
    item_id: str,
    payload: ChecklistUpdateRequest,
) -> dict[str, object]:
    try:
        return update_checklist_item(
            project_name,
            item_id,
            status=payload.status,
            title=payload.title,
            agent=payload.agent,
            acceptance_criteria=payload.acceptance_criteria,
        )
    except PermissionError as exc:
        raise HTTPException(status_code=403, detail=str(exc)) from exc
    except (FileNotFoundError, KeyError) as exc:
        raise HTTPException(status_code=404, detail=str(exc)) from exc
    except ValueError as exc:
        raise HTTPException(status_code=400, detail=str(exc)) from exc


@app.delete("/projects/{project_name}/checklist/{item_id}")
def project_checklist_delete(project_name: str, item_id: str) -> dict[str, object]:
    try:
        return delete_checklist_item(project_name, item_id)
    except PermissionError as exc:
        raise HTTPException(status_code=403, detail=str(exc)) from exc
    except (FileNotFoundError, KeyError) as exc:
        raise HTTPException(status_code=404, detail=str(exc)) from exc


@app.post("/projects/{project_name}/build")
def build_project_from_spec(project_name: str, payload: BuildProjectRequest) -> dict[str, object]:
    from heartbeat import plan_project_from_spec

    try:
        return plan_project_from_spec(
            project_name,
            payload.spec,
            local_first=payload.local_first,
            max_parallel=payload.max_parallel,
            timeout=payload.timeout,
        )
    except PermissionError as exc:
        raise HTTPException(status_code=403, detail=str(exc)) from exc
    except FileNotFoundError as exc:
        raise HTTPException(status_code=404, detail=str(exc)) from exc
    except ValueError as exc:
        raise HTTPException(status_code=400, detail=str(exc)) from exc
    except RuntimeError as exc:
        raise HTTPException(status_code=503, detail=str(exc)) from exc


@app.post("/projects/{project_name}/checklist/autopopulate")
def checklist_autopopulate(project_name: str) -> dict[str, object]:
    from checklist import auto_populate_checklist_if_empty

    try:
        return auto_populate_checklist_if_empty(project_name)
    except PermissionError as exc:
        raise HTTPException(status_code=403, detail=str(exc)) from exc
    except FileNotFoundError as exc:
        raise HTTPException(status_code=404, detail=str(exc)) from exc


@app.post("/projects/{project_name}/checklist/run-parallel")
def checklist_run_parallel(
    project_name: str,
    max_parallel: int = Query(default=2, ge=1, le=4),
    timeout: int = Query(default=120, ge=5, le=600),
) -> dict[str, object]:
    from checklist import run_parallel_checklist_items

    try:
        return run_parallel_checklist_items(project_name, max_parallel=max_parallel, timeout=timeout)
    except PermissionError as exc:
        raise HTTPException(status_code=403, detail=str(exc)) from exc
    except FileNotFoundError as exc:
        raise HTTPException(status_code=404, detail=str(exc)) from exc
    except RuntimeError as exc:
        raise HTTPException(status_code=503, detail=str(exc)) from exc


@app.post("/projects/{project_name}/checklist/run-next")
def project_checklist_run_next(
    project_name: str,
    payload: ChecklistRunRequest | None = None,
) -> dict[str, object]:
    timeout = payload.timeout if payload else 120
    max_iter = payload.max_iterations if payload else 3
    try:
        return run_next_checklist_item(project_name, timeout=timeout, max_iterations=max_iter)
    except PermissionError as exc:
        raise HTTPException(status_code=403, detail=str(exc)) from exc
    except FileNotFoundError as exc:
        raise HTTPException(status_code=404, detail=str(exc)) from exc
    except RuntimeError as exc:
        raise HTTPException(status_code=503, detail=str(exc)) from exc


@app.post("/projects/{project_name}/checklist/{item_id}/run")
def project_checklist_run_item(
    project_name: str,
    item_id: str,
    payload: ChecklistRunRequest | None = None,
) -> dict[str, object]:
    timeout = payload.timeout if payload else 120
    max_iter = payload.max_iterations if payload else 3
    try:
        return run_checklist_item(project_name, item_id, timeout=timeout, max_iterations=max_iter)
    except PermissionError as exc:
        raise HTTPException(status_code=403, detail=str(exc)) from exc
    except (FileNotFoundError, KeyError) as exc:
        raise HTTPException(status_code=404, detail=str(exc)) from exc
    except RuntimeError as exc:
        raise HTTPException(status_code=503, detail=str(exc)) from exc


@app.get("/projects/{project_name}/heartbeat")
def project_heartbeat_get(project_name: str) -> dict[str, object]:
    from checklist import get_project_checklist

    try:
        state = get_project_heartbeat_state(project_name)
        cl = get_project_checklist(project_name)
        next_cl = next(
            (i["title"] for i in cl.get("items", []) if i.get("status") in ("pending", "in_progress", "testing", "reviewing")),
            None,
        )
        next_hb = next(
            (b["title"] for b in (state.get("backlog") or []) if b.get("status") in ("pending", "in_progress", "waiting_approval")),
            None,
        )
        state["next_task"] = next_hb or next_cl
        return state
    except PermissionError as exc:
        raise HTTPException(status_code=403, detail=str(exc)) from exc
    except FileNotFoundError as exc:
        raise HTTPException(status_code=404, detail=str(exc)) from exc


@app.patch("/projects/{project_name}/heartbeat")
def project_heartbeat_toggle(project_name: str, payload: HeartbeatToggleRequest) -> dict[str, object]:
    from checklist import auto_populate_checklist_if_empty

    try:
        state = set_project_heartbeat_enabled(
            project_name,
            payload.enabled,
            interval_seconds=payload.interval_seconds,
            max_run_seconds=payload.max_run_seconds,
            max_retries=payload.max_retries,
        )
        if payload.enabled:
            auto_populate_checklist_if_empty(project_name)
        return state
    except PermissionError as exc:
        raise HTTPException(status_code=403, detail=str(exc)) from exc
    except FileNotFoundError as exc:
        raise HTTPException(status_code=404, detail=str(exc)) from exc


@app.post("/projects/{project_name}/heartbeat/backlog")
def project_heartbeat_backlog_add(project_name: str, payload: HeartbeatBacklogCreateRequest) -> dict[str, object]:
    try:
        item = add_approved_backlog_item(
            project_name,
            title=payload.title,
            acceptance_criteria=payload.acceptance_criteria,
            assigned_agent=payload.assigned_agent,
            reviewer_agent=payload.reviewer_agent,
            priority=payload.priority,
            requires_review=payload.requires_review,
            safe=payload.safe,
            reversible=payload.reversible,
            repeatable=payload.repeatable,
            action_kind=payload.action_kind,
            allowed_paths=payload.allowed_paths,
            dependencies=payload.dependencies,
            item_id=payload.item_id,
            approved=True,
        )
        return {"item": item}
    except PermissionError as exc:
        raise HTTPException(status_code=403, detail=str(exc)) from exc
    except FileNotFoundError as exc:
        raise HTTPException(status_code=404, detail=str(exc)) from exc
    except ValueError as exc:
        raise HTTPException(status_code=400, detail=str(exc)) from exc


@app.post("/projects/{project_name}/heartbeat/tick")
def project_heartbeat_tick(project_name: str, force: bool = False) -> dict[str, object]:
    try:
        return HEARTBEAT_ENGINE.run_project_tick(project_name, force=force)
    except PermissionError as exc:
        raise HTTPException(status_code=403, detail=str(exc)) from exc
    except FileNotFoundError as exc:
        raise HTTPException(status_code=404, detail=str(exc)) from exc


@app.post("/goals/clarify")
def goals_clarify(payload: GoalClarifyRequest) -> dict[str, object]:
    from heartbeat import clarify_goal

    try:
        return clarify_goal(payload.goal, project_name=payload.project)
    except ValueError as exc:
        raise HTTPException(status_code=400, detail=str(exc)) from exc


_ACTIVE_GOAL_RUNS: dict[str, dict[str, object]] = {}
_GOAL_RUNS_LOCK = threading.Lock()


def _emit_goal_run_event(run_id: str, ev: dict[str, object]) -> None:
    with _GOAL_RUNS_LOCK:
        run = _ACTIVE_GOAL_RUNS.get(run_id)
        if not run:
            return
        events = run["events"]  # type: ignore[assignment]
        ev_id = len(events) + 1
        t_sec = round(time.monotonic() - float(run["started_mono"]), 3)
        ev_name = str(ev.get("event") or "")
        ev_data = ev.get("data") or {}
        payload = {"id": ev_id, "t": t_sec, "event": ev_name, "data": ev_data}
        events.append(payload)  # type: ignore[union-attr]
        for q in list(run["subscribers"]):  # type: ignore[arg-type]
            q.put(payload)
    try:
        append_goal_run_event(run_id=run_id, ev_id=ev_id, t=t_sec, event=ev_name, data=dict(ev_data))  # type: ignore[arg-type]
    except Exception:
        pass


def _git_head_short(path_str: str) -> str:
    if not path_str:
        return ""
    import subprocess
    try:
        r = subprocess.run(
            ["git", "rev-parse", "--short", "HEAD"],
            cwd=path_str,
            capture_output=True,
            text=True,
            timeout=3,
        )
        return r.stdout.strip() if r.returncode == 0 else ""
    except Exception:
        return ""


def evaluate_ready_for_review(
    *,
    changed_files: list[str] | None = None,
    checks_passed: bool = False,
    check_exit_code: int | None = None,
    test_count: int = 0,
    commit_sha: str = "",
    current_commit: str = "",
    check_command: str = "",
    review_approved: bool = False,
    worker_agent: str | None = None,
    reviewer_agent: str | None = None,
) -> dict[str, object]:
    """Require a real diff, passing checks on the exact commit, and approval from a different agent."""
    files = [str(f).strip() for f in (changed_files or []) if str(f).strip()]
    has_diff = len(files) > 0
    worker = (worker_agent or "").strip().lower()
    reviewer = (reviewer_agent or "").strip().lower()
    sha = (commit_sha or "").strip()
    cur_sha = (current_commit or "").strip()
    commit_matches = bool(sha and (not cur_sha or sha == cur_sha))
    checks_ok = bool(checks_passed and check_exit_code == 0 and commit_matches)
    independent_approval = bool(review_approved and worker and reviewer and reviewer != worker)
    ready = bool(has_diff and checks_ok and independent_approval)
    if checks_ok and test_count > 0:
        check_summary = f"{test_count} tests passed, {sha}"
    elif checks_ok:
        check_summary = f"Checks passed, {sha}"
    elif check_exit_code not in (None, 0):
        check_summary = f"Checks failed (exit {check_exit_code})"
    else:
        check_summary = "Not tested"
    return {
        "has_diff": has_diff,
        "checks_passed": checks_ok,
        "check_command": check_command,
        "check_exit_code": check_exit_code,
        "test_count": test_count,
        "commit_sha": sha,
        "check_summary": check_summary,
        "review_approved": bool(review_approved),
        "worker_agent": worker,
        "reviewer_agent": reviewer,
        "independent_approval": independent_approval,
        "ready_for_review": ready,
    }


def _latest_project_verification_gate(proj_name: str) -> tuple[bool, bool, str, str, str, int | None, int, str]:
    """Extract (checks_passed, review_approved, worker, reviewer, command, exit_code, test_count, commit_sha)."""
    if not proj_name:
        return False, False, "", "", "", None, 0, ""
    from checklist import get_project_checklist

    try:
        items = list((get_project_checklist(proj_name) or {}).get("items") or [])
    except Exception:
        return False, False, "", "", "", None, 0, ""
    for item in reversed(items):
        if item.get("status") not in ("verified", "done"):
            continue
        evidence = list(item.get("evidence") or [])
        for ev in reversed(evidence):
            tr = ev.get("test_results") or item.get("test_results") or {}
            rv = ev.get("review") or {}
            agents = [str(a).strip() for a in (ev.get("agents") or []) if str(a).strip()]
            worker = agents[0] if agents else str(item.get("agent") or "")
            reviewer = str(rv.get("reviewer") or "")
            checks_ok = bool(tr.get("passed") is True)
            review_ok = bool(rv.get("approved") is True)
            cmd = str(tr.get("command") or "")
            exit_code = tr.get("exit_code")
            test_count = int(tr.get("test_count") or 0)
            sha = str(tr.get("commit_sha") or "")
            if worker or reviewer or checks_ok or review_ok:
                return checks_ok, review_ok, worker, reviewer, cmd, exit_code, test_count, sha
    return False, False, "", "", "", None, 0, ""


@app.post("/goals/runs")
def goals_runs_start(payload: GoalLaunchRequest) -> dict[str, object]:
    from heartbeat import get_pilot_project_name, plan_project_from_spec

    target_project = payload.project or get_pilot_project_name()
    goal_id = payload.goal_id or f"goal_{uuid.uuid4().hex[:8]}"
    run_id = f"run_{uuid.uuid4().hex[:10]}"
    answer_notes = "; ".join(f"{k}: {v}" for k, v in (payload.answers or {}).items() if v)
    enriched_spec = payload.goal if not answer_notes else f"{payload.goal}\n\nPreferences: {answer_notes}"
    use_local = payload.local_first and "frontier model directly" not in answer_notes.lower()

    with _GOAL_RUNS_LOCK:
        _ACTIVE_GOAL_RUNS[run_id] = {
            "run_id": run_id,
            "goal_id": goal_id,
            "project": target_project,
            "goal": payload.goal,
            "status": "running",
            "started_mono": time.monotonic(),
            "events": [],
            "subscribers": [],
            "result": None,
            "error": None,
        }
    create_goal_run_record(run_id=run_id, goal_id=goal_id, project=target_project, goal=payload.goal, status="running")
    EVENT_BUS.publish("goal_run_started", {"run_id": run_id, "goal_id": goal_id, "project": target_project})

    def _worker() -> None:
        try:
            node_id = (payload.node_id or "").strip()
            if node_id:
                nodes = {n["id"]: n for n in load_nodes()}
                node = nodes.get(node_id)
                if node is None:
                    raise ValueError(f"Unknown node: {node_id}")
                if not node.get("local"):
                    token = os.environ.get("NODE_AUTH_TOKEN", "").strip()
                    if not token:
                        raise RuntimeError("NODE_AUTH_TOKEN is not configured on the hub.")
                    base_url = node["url"].rstrip("/")
                    headers = {"Authorization": f"Bearer {token}"}
                    start_resp = httpx.post(
                        f"{base_url}/goals/runs",
                        headers=headers,
                        json={
                            "goal": payload.goal,
                            "goal_id": goal_id,
                            "project": target_project,
                            "answers": payload.answers,
                            "local_first": use_local,
                            "max_parallel": payload.max_parallel,
                        },
                        timeout=30.0,
                    )
                    start_resp.raise_for_status()
                    remote_run_id = start_resp.json()["run_id"]
                    with httpx.stream("GET", f"{base_url}/goals/runs/{remote_run_id}/stream", headers=headers, timeout=None) as stream:
                        for line in stream.iter_lines():
                            if line.startswith("data: "):
                                ev = json.loads(line[6:])
                                _emit_goal_run_event(run_id, ev)
                                if ev.get("event") in ("run.finished", "run.failed", "run.cancelled"):
                                    break
                    final_resp = httpx.get(f"{base_url}/goals/runs/{remote_run_id}", headers=headers, timeout=15.0)
                    final_data = final_resp.json() if final_resp.status_code == 200 else {}
                    with _GOAL_RUNS_LOCK:
                        run = _ACTIVE_GOAL_RUNS[run_id]
                        run["status"] = final_data.get("status", "finished")
                        run["result"] = final_data.get("result")
                        run["error"] = final_data.get("error")
                    return

            res = plan_project_from_spec(
                target_project,
                enriched_spec,
                local_first=use_local,
                max_parallel=payload.max_parallel,
                goal_id=goal_id,
                on_event=lambda ev: _emit_goal_run_event(run_id, ev),
            )
            with _GOAL_RUNS_LOCK:
                run = _ACTIVE_GOAL_RUNS[run_id]
                run["status"] = "finished"
                run["result"] = res
            update_goal_run_record(run_id=run_id, status="finished", result=res, error=None)
            _emit_goal_run_event(run_id, {"event": "run.finished", "data": {"goal_id": goal_id}})
        except Exception as exc:  # noqa: BLE001
            with _GOAL_RUNS_LOCK:
                run = _ACTIVE_GOAL_RUNS[run_id]
                run["status"] = "failed"
                run["error"] = str(exc)
            update_goal_run_record(run_id=run_id, status="failed", result=None, error=str(exc))
            _emit_goal_run_event(run_id, {"event": "run.failed", "data": {"reason": str(exc)}})
        finally:
            EVENT_BUS.publish("goal_run_finished", {"run_id": run_id, "goal_id": goal_id, "project": target_project})

    threading.Thread(target=_worker, daemon=True).start()
    return {"run_id": run_id, "goal_id": goal_id, "project": target_project, "status": "running"}


@app.get("/goals/runs/{run_id}")
def goals_runs_get(run_id: str) -> dict[str, object]:
    with _GOAL_RUNS_LOCK:
        run = _ACTIVE_GOAL_RUNS.get(run_id)
        if run:
            return {
                "run_id": run["run_id"],
                "goal_id": run["goal_id"],
                "project": run["project"],
                "status": run["status"],
                "events": list(run["events"]),  # type: ignore[arg-type]
                "result": run["result"],
                "error": run["error"],
            }
    persisted = get_goal_run_record(run_id)
    if not persisted:
        raise HTTPException(status_code=404, detail="Run not found.")
    return persisted


@app.get("/goals/runs/{run_id}/stream")
def goals_runs_stream(run_id: str) -> StreamingResponse:
    with _GOAL_RUNS_LOCK:
        run = _ACTIVE_GOAL_RUNS.get(run_id)
        if not run:
            raise HTTPException(status_code=404, detail="Run not found.")
        sub_q: queue.Queue[dict[str, object]] = queue.Queue()
        for existing in list(run["events"]):  # type: ignore[arg-type]
            sub_q.put(existing)
        run["subscribers"].append(sub_q)  # type: ignore[union-attr]

    def _gen():
        try:
            while True:
                try:
                    ev = sub_q.get(timeout=15)
                    yield f"data: {json.dumps(ev)}\n\n"
                    if ev.get("event") in ("run.finished", "run.failed", "run.cancelled"):
                        break
                except queue.Empty:
                    yield ": keepalive\n\n"
        finally:
            with _GOAL_RUNS_LOCK:
                r = _ACTIVE_GOAL_RUNS.get(run_id)
                if r and sub_q in r["subscribers"]:  # type: ignore[operator]
                    r["subscribers"].remove(sub_q)  # type: ignore[union-attr]

    return StreamingResponse(_gen(), media_type="text/event-stream")


@app.post("/goals/launch")
def goals_launch(payload: GoalLaunchRequest) -> dict[str, object]:
    from heartbeat import get_pilot_project_name, plan_project_from_spec

    target_project = payload.project or get_pilot_project_name()
    answer_notes = "; ".join(f"{k}: {v}" for k, v in (payload.answers or {}).items() if v)
    enriched_spec = payload.goal if not answer_notes else f"{payload.goal}\n\nPreferences: {answer_notes}"
    use_local = payload.local_first and "frontier model directly" not in answer_notes.lower()
    try:
        res = plan_project_from_spec(
            target_project,
            enriched_spec,
            local_first=use_local,
            max_parallel=payload.max_parallel,
            goal_id=payload.goal_id,
        )
        pending_props = [
            p for p in list_proposal_records(status="pending", limit=10)
            if str(p.get("project_name") or Path(str(p.get("project_path") or "")).name) == target_project
        ]
        latest_prop = pending_props[0] if pending_props else {}
        checks_ok, review_ok, worker, reviewer, cmd, exit_code, test_count, sha = _latest_project_verification_gate(target_project)
        cur_sha = _git_head_short(str(latest_prop.get("worktree_path") or latest_prop.get("project_path") or ""))
        gate = evaluate_ready_for_review(
            changed_files=list(latest_prop.get("changed_files") or []),
            checks_passed=checks_ok,
            check_exit_code=exit_code,
            test_count=test_count,
            commit_sha=sha,
            current_commit=cur_sha,
            check_command=cmd,
            review_approved=review_ok,
            worker_agent=worker,
            reviewer_agent=reviewer,
        )
        res.update(gate)
        res["changed_files"] = list(latest_prop.get("changed_files") or [])
        if latest_prop.get("id"):
            res["proposal_id"] = latest_prop["id"]
        return res
    except PermissionError as exc:
        raise HTTPException(status_code=403, detail=str(exc)) from exc
    except FileNotFoundError as exc:
        raise HTTPException(status_code=404, detail=str(exc)) from exc
    except ValueError as exc:
        raise HTTPException(status_code=400, detail=str(exc)) from exc


@app.get("/heartbeat/queue")
def heartbeat_queue_list(auto_seed: bool = True) -> dict[str, object]:
    from checklist import list_all_prioritized_tasks, list_all_verified_tasks
    from heartbeat import get_pilot_project_name, is_scheduler_enabled

    tasks = list_all_prioritized_tasks(auto_seed=auto_seed)
    verified = list_all_verified_tasks(limit=10)
    pending_props = list_proposal_records(status="pending", limit=10)
    for p in pending_props:
        wt = Path(str(p.get("worktree_path") or ""))
        proj_name = str(p.get("project_name") or Path(str(p.get("project_path") or "")).name)
        if proj_name and wt.is_dir() and (wt / "index.html").is_file():
            p["preview_url"] = f"/preview/{proj_name}/?proposal_id={p['id']}"
            p["project_name"] = proj_name
        elif proj_name:
            p["project_name"] = proj_name
        checks_ok, review_ok, worker, reviewer, cmd, exit_code, test_count, sha = _latest_project_verification_gate(proj_name)
        cur_sha = _git_head_short(str(wt if wt.is_dir() else (p.get("project_path") or "")))
        gate = evaluate_ready_for_review(
            changed_files=list(p.get("changed_files") or []),
            checks_passed=bool(p.get("checks_passed") if "checks_passed" in p else checks_ok),
            check_exit_code=p.get("check_exit_code") if "check_exit_code" in p else exit_code,
            test_count=int(p.get("test_count") if "test_count" in p else test_count),
            commit_sha=str(p.get("commit_sha") or sha),
            current_commit=cur_sha,
            check_command=str(p.get("check_command") or cmd),
            review_approved=bool(p.get("review_approved") if "review_approved" in p else review_ok),
            worker_agent=str(p.get("worker_agent") or worker),
            reviewer_agent=str(p.get("reviewer_agent") or reviewer),
        )
        p.update(gate)
    with _GOAL_RUNS_LOCK:
        active_procs = [
            {"run_id": r["run_id"], "goal_id": r["goal_id"], "project": r["project"], "goal": r["goal"]}
            for r in _ACTIVE_GOAL_RUNS.values()
            if r["status"] == "running"
        ]
    pilot = get_pilot_project_name()
    pilot_hb_enabled = False
    pilot_hb_last_tick = None
    pilot_hb_interval = 3600
    target_hb_proj = pilot or (tasks[0]["project"] if tasks else "")
    if target_hb_proj:
        try:
            hb_state = get_project_heartbeat_state(target_hb_proj)
            cfg = hb_state.get("config") or {}
            pilot_hb_enabled = bool(cfg.get("enabled"))
            pilot_hb_last_tick = cfg.get("last_tick_at")
            pilot_hb_interval = int(cfg.get("interval_seconds") or 3600)
        except Exception:
            pilot_hb_enabled = False
    return {
        "tasks": tasks,
        "verified": verified,
        "pending_proposals": pending_props,
        "active_processes": active_procs,
        "scheduler_enabled": is_scheduler_enabled(),
        "pilot_project": pilot,
        "pilot_heartbeat_enabled": pilot_hb_enabled,
        "pilot_heartbeat_last_tick_at": pilot_hb_last_tick,
        "pilot_heartbeat_interval": pilot_hb_interval,
    }


@app.get("/projects/{project_name}/steer")
def project_steer_list(project_name: str, status: str | None = None) -> dict[str, object]:
    try:
        resolve_project_by_name(project_name)
    except PermissionError as exc:
        raise HTTPException(status_code=403, detail=str(exc)) from exc
    except FileNotFoundError as exc:
        raise HTTPException(status_code=404, detail=str(exc)) from exc
    return {"comments": list_steering_comments(project_name, status=status)}


@app.post("/projects/{project_name}/steer")
def project_steer_add(project_name: str, payload: SteerCommentRequest) -> dict[str, object]:
    from checklist import add_checklist_items, reorder_prioritized_tasks

    try:
        resolve_project_by_name(project_name)
    except PermissionError as exc:
        raise HTTPException(status_code=403, detail=str(exc)) from exc
    except FileNotFoundError as exc:
        raise HTTPException(status_code=404, detail=str(exc)) from exc

    rec = create_steering_comment(
        project_name=project_name,
        comment=payload.comment.strip(),
        proposal_id=payload.proposal_id,
        task_id=payload.task_id,
        x_pct=payload.x_pct,
        y_pct=payload.y_pct,
        selector=payload.selector,
    )
    title = payload.comment.strip()[:120]
    added = add_checklist_items(
        project_name,
        [title],
        agent="auto",
        goal_id=f"steer_{rec['id']}",
        item_type="steer",
    )
    created_item = (added.get("created") or [{}])[0]
    if created_item.get("id"):
        reorder_prioritized_tasks([{"project": project_name, "id": created_item["id"]}])
    EVENT_BUS.publish("steering_comment", {"project": project_name, "comment": rec})
    return {"comment": rec, "task": created_item}


@app.post("/heartbeat/queue/reorder")
def heartbeat_queue_reorder(payload: dict[str, object]) -> dict[str, object]:
    from checklist import reorder_prioritized_tasks

    order = payload.get("order") if isinstance(payload, dict) else None
    if not isinstance(order, list):
        raise HTTPException(status_code=400, detail="order must be a list of {project, id}.")
    tasks = reorder_prioritized_tasks([e for e in order if isinstance(e, dict)])
    return {"tasks": tasks}


@app.post("/heartbeat/queue/prioritize")
def heartbeat_queue_prioritize() -> dict[str, object]:
    from checklist import prioritize_all_tasks_with_hermes

    return {"tasks": prioritize_all_tasks_with_hermes()}


@app.get("/heartbeat/approvals")
def heartbeat_approvals_list(status: str | None = "pending") -> dict[str, object]:
    return {"approvals": list_heartbeat_approvals(status=status)}


@app.post("/heartbeat/approvals/{approval_id}/approve")
def heartbeat_approval_approve(approval_id: str) -> dict[str, object]:
    try:
        return {"approval": resolve_heartbeat_approval(approval_id, "approved")}
    except KeyError as exc:
        raise HTTPException(status_code=404, detail=str(exc)) from exc
    except ValueError as exc:
        raise HTTPException(status_code=400, detail=str(exc)) from exc


@app.post("/heartbeat/approvals/{approval_id}/reject")
def heartbeat_approval_reject(approval_id: str) -> dict[str, object]:
    try:
        return {"approval": resolve_heartbeat_approval(approval_id, "rejected")}
    except KeyError as exc:
        raise HTTPException(status_code=404, detail=str(exc)) from exc
    except ValueError as exc:
        raise HTTPException(status_code=400, detail=str(exc)) from exc


@app.get("/nodes")
def list_nodes() -> dict[str, object]:
    return {"nodes": load_nodes()}


@app.get("/nodes/{node_id}/health")
def probe_node(node_id: str) -> dict[str, object]:
    nodes = {n["id"]: n for n in load_nodes()}
    if node_id not in nodes:
        raise HTTPException(status_code=404, detail=f"Unknown node: {node_id}")
    node = nodes[node_id]
    if node.get("local"):
        return {"id": node_id, "online": True, "local": True, "url": node["url"]}
    token = os.environ.get("NODE_AUTH_TOKEN", "")
    headers = {"Authorization": f"Bearer {token}"} if token else {}
    try:
        resp = httpx.get(f"{node['url'].rstrip('/')}/health", headers=headers, timeout=4.0)
        return {
            "id": node_id,
            "online": resp.status_code == 200,
            "status_code": resp.status_code,
            "data": resp.json() if resp.status_code == 200 else resp.text[:200],
        }
    except Exception as exc:  # noqa: BLE001
        return {"id": node_id, "online": False, "error": str(exc)}
