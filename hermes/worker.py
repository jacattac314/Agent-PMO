"""Cross-platform worker node daemon (MacBook macOS, Surface Windows, Linux) on :8766.

Enforces:
- Constant-time Bearer token auth (`503` if unconfigured, `401` if invalid/missing)
- Shared PolicyEngine evaluation locally at the worker (defense-in-depth)
- Idempotent execution by `job_id` so duplicate dispatches never replay side effects
"""

from __future__ import annotations

import argparse
import datetime as dt
import hmac
import os
import platform
from pathlib import Path
from typing import Any

from fastapi import FastAPI, Header, HTTPException
from pydantic import BaseModel, Field

from hermes import __version__
from hermes.policy import Decision, PolicyEngine, PolicyRequest, State, resolve_project_by_name
from hermes.providers import AgentProvider, FakeProvider, LocalModelProvider, SubscriptionCLIProvider
from hermes.redaction import redact_text
from hermes.router import MultiAgentRouter
from hermes.sandbox import CLAUDE_CONFINED, CODEX_CONFINED, GEMINI_PROVIDER_DOMAINS
from hermes.security import verify_bearer_token
from hermes.storage import HermesStore
from hermes.worktree import run_trusted_checks


def load_node_auth_token(explicit_token: str | None = None) -> str:
    if explicit_token is not None:
        return explicit_token.strip()
    env_tok = os.environ.get("NODE_AUTH_TOKEN", "").strip()
    if env_tok:
        return env_tok
    token_file = Path.home() / ".hermes_node_token"
    if token_file.is_file():
        return token_file.read_text(encoding="utf-8").strip()
    return ""


def detect_platform_name() -> str:
    sys_name = platform.system().lower()
    if sys_name == "darwin":
        return "macos"
    if sys_name == "windows":
        return "windows"
    return "linux"


class WorkerChatRequest(BaseModel):
    message: str = Field(..., min_length=1, max_length=8000)
    project: str = ""
    agents: list[str] | None = None
    mode: str = "coordinate"
    timeout: int = Field(default=120, ge=5, le=600)


class WorkerJobExecuteRequest(BaseModel):
    job_id: str = Field(..., min_length=1, max_length=128)
    action: str = Field(..., min_length=1, max_length=64)
    project: str = Field(..., min_length=1, max_length=128)
    payload: dict[str, Any] = Field(default_factory=dict)
    payload_hash: str = ""
    approval: dict[str, Any] | None = None


def create_worker_app(
    *,
    node_id: str = "macbook",
    store: HermesStore | None = None,
    allowed_roots: list[str | Path] | None = None,
    providers: dict[str, AgentProvider] | None = None,
    auth_token: str | None = None,
    platform_override: str | None = None,
    capabilities: list[str] | None = None,
    project_checks: dict[str, list[list[str]]] | None = None,
    policy_engine: PolicyEngine | None = None,
    clock: Any = None,
) -> FastAPI:
    worker_store = store or HermesStore(":memory:")
    worker_store.recover_on_startup()
    roots = [Path(r) for r in (allowed_roots or [Path.cwd()])]
    worker_platform = platform_override or detect_platform_name()
    worker_caps = list(capabilities or ["cli", "files", "worktree"])
    checks_map = {k: list(v) for k, v in (project_checks or {}).items()}
    worker_clock = clock or (lambda: dt.datetime.now(dt.timezone.utc))
    worker_providers = providers or {
        "claude": SubscriptionCLIProvider(name="claude", binary="claude", base_args=["-p", *CLAUDE_CONFINED]),
        "codex": SubscriptionCLIProvider(name="codex", binary="codex", base_args=["exec", *CODEX_CONFINED]),
        "gemini": SubscriptionCLIProvider(
            name="gemini",
            binary="gemini",
            base_args=["-p"],
            sandbox_domains=GEMINI_PROVIDER_DOMAINS,
        ),
        "local": LocalModelProvider(),
    }
    router = MultiAgentRouter(providers=worker_providers, store=worker_store, node_id=node_id)
    policy = policy_engine or PolicyEngine(allowed_roots=roots, authorized_devices={node_id})

    app = FastAPI(title=f"Hermes Worker ({node_id})", version=__version__)
    app.state.store = worker_store
    app.state.router = router
    app.state.policy = policy
    app.state.side_effect_counter = 0

    def _require_auth(authorization: str | None) -> None:
        token = load_node_auth_token(auth_token)
        ok, status, reason = verify_bearer_token(authorization, token)
        if not ok:
            raise HTTPException(status_code=status, detail=reason)

    def _discover_projects() -> list[str]:
        found: set[str] = set()
        for root in roots:
            resolved = Path(os.path.expanduser(str(root))).resolve(strict=False)
            if resolved.is_dir():
                for child in resolved.iterdir():
                    if child.is_dir() and not child.name.startswith("."):
                        found.add(child.name)
        return sorted(found)

    @app.get("/health")
    def worker_health(authorization: str | None = Header(default=None)) -> dict[str, Any]:
        _require_auth(authorization)
        return {
            "ok": True,
            "role": "worker-node",
            "node_id": node_id,
            "platform": worker_platform,
            "capabilities": worker_caps,
            "agents": {name: prov.health() for name, prov in worker_providers.items()},
            "projects": _discover_projects(),
            "active_jobs": len(worker_store.list_jobs(state=State.RUNNING.value)),
        }

    @app.post("/chat/send")
    def worker_chat_send(
        req: WorkerChatRequest,
        authorization: str | None = Header(default=None),
        traceparent: str | None = Header(default=None),
    ) -> dict[str, Any]:
        from hermes.telemetry import HermesTracer, parse_traceparent

        _require_auth(authorization)
        cwd = str(roots[0])
        if req.project:
            ok_proj, proj_path, reason = resolve_project_by_name(req.project, roots)
            if not ok_proj or proj_path is None:
                raise HTTPException(status_code=403, detail=reason)
            pol = policy.evaluate(
                PolicyRequest(action="chat_read", project=req.project, device=node_id, project_path=str(proj_path))
            )
            if pol.decision == Decision.DENY:
                raise HTTPException(status_code=403, detail=pol.reason)
            cwd = str(proj_path)

        trace_id, parent_span_id = parse_traceparent(traceparent)
        tracer = HermesTracer(worker_store, service_name=f"hermes-worker-{node_id}")
        with tracer.span("worker_chat_send", trace_id=trace_id, parent_span_id=parent_span_id, node_id=node_id, project=req.project):
            return router.dispatch_turn(
                message=req.message,
                project=req.project,
                cwd=cwd,
                explicit_agents=req.agents,
                mode=req.mode,
                timeout=req.timeout,
                sender="hub-forward",
            )

    @app.post("/jobs/execute")
    def worker_execute_job(
        req: WorkerJobExecuteRequest,
        authorization: str | None = Header(default=None),
        traceparent: str | None = Header(default=None),
    ) -> dict[str, Any]:
        _require_auth(authorization)

        # Verification Gate #3: Duplicate job_id NEVER causes a second side effect.
        def _already_known(existing: dict[str, Any]) -> dict[str, Any]:
            return {
                "ok": existing["state"] in (State.VERIFIED.value, State.UNVERIFIED.value),
                "idempotent_replay": True,
                "job_id": existing["job_id"],
                "node_id": node_id,
                "state": existing["state"],
                "evidence": existing["evidence"],
                "error": existing["error"],
            }

        existing = worker_store.get_job(req.job_id)
        if existing is not None:
            return _already_known(existing)

        ok_proj, proj_path, reason = resolve_project_by_name(req.project, roots)
        if not ok_proj or proj_path is None:
            raise HTTPException(status_code=403, detail=reason)

        # Shared policy gate re-evaluated locally at the worker (defense-in-depth).
        pol = policy.evaluate(
            PolicyRequest(action=req.action, project=req.project, device=node_id, project_path=str(proj_path))
        )
        if pol.decision == Decision.DENY:
            raise HTTPException(status_code=403, detail=f"worker policy denied: {pol.reason}")

        job, created = worker_store.create_or_get_job(
            job_id=req.job_id,
            idempotency_key=req.job_id,
            project=req.project,
            node_id=node_id,
            action=req.action,
            payload=req.payload,
            sensitive=pol.sensitive,
            state=State.READY.value,
        )
        if not created:  # the same job arrived twice at once, and the other request has it
            return _already_known(job)
        if req.payload_hash and not hmac.compare_digest(req.payload_hash, str(job["payload_hash"])):
            worker_store.update_job(req.job_id, state=State.DENIED.value, error="payload_hash mismatch")
            raise HTTPException(status_code=403, detail="payload_hash mismatch")

        if pol.decision == Decision.REQUIRE_APPROVAL:
            ok_apr, apr_reason = policy.validate_approval(req.approval, job=job, now=worker_clock())
            if not ok_apr:
                worker_store.update_job(req.job_id, state=State.DENIED.value, error=apr_reason)
                raise HTTPException(status_code=403, detail=f"worker approval revalidation failed: {apr_reason}")

        worker_store.update_job(req.job_id, state=State.RUNNING.value)
        app.state.side_effect_counter += 1

        try:
            if req.action == "run_tests":
                cmds = checks_map.get(req.project, [])
                check_ev = run_trusted_checks(proj_path, cmds)
                passed = bool(check_ev.get("passed"))
                final_state = State.VERIFIED.value if passed else State.FAILED.value
                worker_store.update_job(
                    req.job_id,
                    state=final_state,
                    evidence={"device": node_id, "platform": worker_platform, "checks": check_ev},
                    error="" if passed else "one or more trusted checks failed",
                )
                return {
                    "ok": passed,
                    "idempotent_replay": False,
                    "job_id": req.job_id,
                    "node_id": node_id,
                    "state": final_state,
                    "evidence": {"device": node_id, "platform": worker_platform, "checks": check_ev},
                }

            message = str(req.payload.get("message", f"Execute {req.action} for {req.project}"))
            try:
                raw_timeout = int(req.payload.get("timeout", 120))
            except (TypeError, ValueError):
                raw_timeout = 120
            clamped_timeout = max(5, min(raw_timeout, 600))
            turn = router.dispatch_turn(
                message=message,
                project=req.project,
                cwd=str(proj_path),
                explicit_agents=req.payload.get("agents"),
                mode=str(req.payload.get("mode", "coordinate")),
                timeout=clamped_timeout,
                sender="worker-job",
            )
            final_state = State.UNVERIFIED.value if turn.get("ok") else State.FAILED.value
            worker_store.update_job(
                req.job_id,
                state=final_state,
                evidence={"device": node_id, "platform": worker_platform, "turn": turn},
                error="" if turn.get("ok") else turn.get("summary", "execution failed"),
            )
            return {
                "ok": bool(turn.get("ok")),
                "idempotent_replay": False,
                "job_id": req.job_id,
                "node_id": node_id,
                "state": final_state,
                "evidence": {"device": node_id, "platform": worker_platform, "turn": turn},
            }
        except HTTPException:
            raise
        except Exception as exc:
            err_msg = redact_text(f"{type(exc).__name__}: {exc}")
            worker_store.update_job(
                req.job_id,
                state=State.FAILED.value,
                evidence={"device": node_id, "platform": worker_platform},
                error=err_msg,
            )
            raise HTTPException(status_code=500, detail=err_msg) from exc

    return app


def _parse_csv_env(raw: str | None) -> list[str]:
    return [part.strip() for part in (raw or "").split(",") if part.strip()]


def main(argv: list[str] | None = None) -> None:  # pragma: no cover - CLI entrypoint
    import uvicorn

    parser = argparse.ArgumentParser(description="Run Hermes cross-platform worker daemon")
    parser.add_argument("--node-id", default=os.environ.get("HERMES_NODE_ID", "worker"))
    parser.add_argument("--host", default=os.environ.get("HERMES_WORKER_HOST", "127.0.0.1"))
    parser.add_argument("--port", type=int, default=int(os.environ.get("HERMES_WORKER_PORT", "8766")))
    parser.add_argument("--db", default=os.environ.get("HERMES_WORKER_DB", str(Path.home() / ".overseer" / "worker.sqlite")))
    parser.add_argument("--root", action="append", default=None)
    parser.add_argument("--demo-fake", action="store_true", help="Use FakeProvider for local smoke testing")
    args = parser.parse_args(argv)

    if args.root:
        roots = [r for raw in args.root for r in _parse_csv_env(raw)]
    else:
        roots = _parse_csv_env(os.environ.get("ALLOWED_PROJECT_ROOTS")) or [str(Path.home() / "Projects")]
    providers = {"claude": FakeProvider("claude"), "codex": FakeProvider("codex")} if args.demo_fake else None
    app = create_worker_app(
        node_id=args.node_id,
        store=HermesStore(args.db),
        allowed_roots=roots,
        providers=providers,
    )
    uvicorn.run(app, host=args.host, port=args.port)
