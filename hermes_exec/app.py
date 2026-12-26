"""HTTP service. A session or token can ask for a command; only a passkey signature over it can run it."""
from __future__ import annotations

import json
import secrets
import time
from pathlib import Path
from typing import Any

from fastapi import Depends, FastAPI, HTTPException, Request, Response
from fastapi.responses import FileResponse, JSONResponse
from pydantic import BaseModel, Field
from starlette.middleware.trustedhost import TrustedHostMiddleware
from webauthn import generate_registration_options, options_to_json, verify_authentication_response, verify_registration_response
from webauthn.helpers import base64url_to_bytes, bytes_to_base64url
from webauthn.helpers.structs import AuthenticatorSelectionCriteria, ResidentKeyRequirement, UserVerificationRequirement

from . import preview, runner
from .commands import Config, Refused, build_envelope, canonical, digest, say
from .store import Store

STATIC = Path(__file__).parent / "static"
COOKIE = "__Host-hermes_exec"
SESSION_S = 30 * 86400
CODE_TRIES = 5


class Ask(BaseModel):
    text: str = Field(min_length=1, max_length=200)


class Signed(BaseModel):
    credential: dict[str, Any]


class Code(BaseModel):
    code: str = Field(min_length=1, max_length=40)


class Enroll(Code, Signed):
    pass


def new_enroll_code(store: Store) -> str:
    """Printed on the host only, so adding a phone needs access to the computer itself."""
    store.revoke("enroll")
    store.run("DELETE FROM secrets WHERE kind='enroll_miss'")
    raw = secrets.token_hex(5)
    store.issue("enroll", 600, raw)
    return f"{raw[:5]}-{raw[5:]}"


def create_app(cfg: Config, store: Store, grab: preview.Grab = preview.capture) -> FastAPI:
    store.recover()
    live = preview.Live(grab)
    app = FastAPI(title="Hermes Exec", docs_url=None, redoc_url=None, openapi_url=None)
    app.add_middleware(TrustedHostMiddleware, allowed_hosts=[cfg.rp_id, "127.0.0.1", "localhost"])

    @app.middleware("http")
    async def headers(request: Request, call_next: Any) -> Response:
        res = await call_next(request)
        res.headers["Content-Security-Policy"] = "default-src 'self'; img-src 'self' blob:; frame-ancestors 'none'; base-uri 'none'; form-action 'none'"
        res.headers["X-Content-Type-Options"] = "nosniff"
        res.headers["Referrer-Policy"] = "no-referrer"
        res.headers["Cache-Control"] = "no-store"
        return res

    @app.exception_handler(Refused)
    async def refused(_: Request, exc: Refused) -> JSONResponse:
        return JSONResponse({"say": str(exc)}, status_code=422)

    def same_origin(request: Request) -> None:
        if request.headers.get("origin") != cfg.origin:
            raise HTTPException(403, "wrong origin")

    def session(request: Request) -> None:
        if request.method != "GET":
            same_origin(request)
        if not store.check("session", request.cookies.get(COOKIE, "")):
            raise HTTPException(401, "locked")

    def session_or_token(request: Request) -> None:
        scheme, _, token = request.headers.get("authorization", "").partition(" ")
        if scheme.lower() == "bearer":
            if not store.check("token", token.strip()):
                raise HTTPException(401, "bad token")
            return
        session(request)

    def start_session(res: Response) -> None:
        res.set_cookie(COOKIE, store.issue("session", SESSION_S), max_age=SESSION_S, secure=True, httponly=True, samesite="strict")

    def passkeys() -> list[str]:
        return [bytes_to_base64url(r["id"]) for r in store.all("SELECT id FROM passkeys")]

    def verify_passkey(credential: dict[str, Any], challenge: bytes) -> None:
        """Raise unless an enrolled phone signed exactly this challenge, on this site, after Face ID."""
        try:
            rows = store.all("SELECT * FROM passkeys WHERE id=?", base64url_to_bytes(credential["id"]))
            ok = verify_authentication_response(
                credential=credential, expected_challenge=challenge, expected_rp_id=cfg.rp_id, expected_origin=cfg.origin,
                credential_public_key=rows[0]["public_key"], credential_current_sign_count=rows[0]["sign_count"],
                require_user_verification=True,
            )
        except Exception as exc:  # any verification problem at all means "not approved"
            raise Refused("That approval doesn't match this command. Nothing ran.") from exc
        store.run("UPDATE passkeys SET sign_count=? WHERE id=?", ok.new_sign_count, rows[0]["id"])

    def view(row: Any) -> dict[str, Any]:
        out = {k: row[k] for k in ("id", "state", "exit_code", "output", "say", "run_ms", "envelope")}
        if row["state"] == "pending":
            out |= {"rp_id": cfg.rp_id, "passkeys": passkeys()}
        return out

    def load(rid: str) -> Any:
        store.expire_old()
        row = store.get_request(rid)
        if not row:
            raise HTTPException(404, "no such request")
        return row

    # Page

    @app.get("/")
    def page() -> FileResponse:
        return FileResponse(STATIC / "index.html")

    @app.get("/{name}.{ext}")
    def asset(name: str, ext: str) -> FileResponse:
        if f"{name}.{ext}" not in ("app.js", "app.css"):
            raise HTTPException(404)
        return FileResponse(STATIC / f"{name}.{ext}")

    # Adding a phone and unlocking

    def code_ok(code: str) -> str:
        raw = code.replace("-", "").replace(" ", "").lower()
        if store.check("enroll", raw):
            return raw
        store.issue("enroll_miss", 600)
        if len(store.all("SELECT 1 FROM secrets WHERE kind='enroll_miss' AND expires_at>?", time.time())) >= CODE_TRIES:
            store.revoke("enroll")
        store.audit("enroll_refused")
        raise HTTPException(403, "That code is wrong or has expired.")

    @app.post("/v1/enroll/options", dependencies=[Depends(same_origin)])
    def enroll_options(body: Code) -> Response:
        code_ok(body.code)
        challenge = secrets.token_bytes(32)
        store.issue("enroll_challenge", 300, bytes_to_base64url(challenge))
        opts = generate_registration_options(
            rp_id=cfg.rp_id, rp_name="Hermes", user_name=cfg.user, user_id=cfg.user.encode(), challenge=challenge,
            authenticator_selection=AuthenticatorSelectionCriteria(
                resident_key=ResidentKeyRequirement.REQUIRED, user_verification=UserVerificationRequirement.REQUIRED
            ),
        )
        return Response(options_to_json(opts), media_type="application/json")

    def challenge_of(credential: dict[str, Any], kind: str) -> bytes:
        try:
            sent = json.loads(base64url_to_bytes(credential["response"]["clientDataJSON"]))["challenge"]
        except Exception as exc:
            raise HTTPException(400, "bad credential") from exc
        if not store.consume(kind, sent):
            raise HTTPException(403, "expired, try again")
        return base64url_to_bytes(sent)

    @app.post("/v1/enroll", dependencies=[Depends(same_origin)])
    def enroll(body: Enroll, res: Response) -> dict[str, bool]:
        raw = code_ok(body.code)
        challenge = challenge_of(body.credential, "enroll_challenge")
        try:
            v = verify_registration_response(
                credential=body.credential, expected_challenge=challenge, expected_rp_id=cfg.rp_id,
                expected_origin=cfg.origin, require_user_verification=True,
            )
        except Exception as exc:
            raise HTTPException(403, "This passkey could not be verified.") from exc
        if not store.consume("enroll", raw):
            raise HTTPException(403, "That code was already used.")
        store.run("INSERT INTO passkeys VALUES (?,?,?)", v.credential_id, v.credential_public_key, v.sign_count)
        store.audit("phone_added", passkey=bytes_to_base64url(v.credential_id))
        start_session(res)
        return {"ok": True}

    @app.post("/v1/login/options", dependencies=[Depends(same_origin)])
    def login_options() -> dict[str, Any]:
        challenge = store.issue("login_challenge", 300, bytes_to_base64url(secrets.token_bytes(32)))
        return {"challenge": challenge, "rp_id": cfg.rp_id, "passkeys": passkeys()}

    @app.post("/v1/login", dependencies=[Depends(same_origin)])
    def login(body: Signed, res: Response) -> dict[str, bool]:
        verify_passkey(body.credential, challenge_of(body.credential, "login_challenge"))
        start_session(res)
        return {"ok": True}

    # Ask, approve, run

    @app.post("/v1/requests", status_code=201, dependencies=[Depends(session_or_token)])
    def ask(body: Ask) -> dict[str, Any]:
        envelope = build_envelope(cfg, body.text, time.time())
        store.add_request(envelope, canonical(envelope))
        out = view(store.get_request(envelope["id"]))
        return out | {"say": f"Approve {envelope['command']} on {envelope['project']} on your iPhone."}

    @app.get("/v1/requests", dependencies=[Depends(session)])
    def pending() -> list[dict[str, Any]]:
        store.expire_old()
        return [view(r) for r in store.all("SELECT * FROM requests WHERE state='pending' ORDER BY rowid DESC LIMIT 5")]

    @app.get("/v1/requests/{rid}", dependencies=[Depends(session_or_token)])
    def status(rid: str, wait: int = 0) -> dict[str, Any]:
        """`wait` holds the reply until there is a result, so a Shortcut can ask once and speak it."""
        end = time.monotonic() + min(max(wait, 0), 55)
        while (row := load(rid))["state"] in ("pending", "running") and time.monotonic() < end:
            time.sleep(0.2)
        return view(row)

    @app.post("/v1/requests/{rid}/deny", dependencies=[Depends(session)])
    def deny(rid: str) -> dict[str, Any]:
        load(rid)
        if store.move(rid, "pending", "denied"):
            store.audit("denied", rid)
        return view(load(rid))

    @app.post("/v1/requests/{rid}/approve", dependencies=[Depends(session)])
    def approve(rid: str, body: Signed) -> dict[str, Any]:
        row = load(rid)
        try:
            if row["state"] != "pending":
                raise Refused(f"This request is already {row['state']}. Nothing ran.")
            verify_passkey(body.credential, digest(row["envelope"]))
            # From here on only the text that was signed is used.
            envelope = json.loads(row["envelope"])
            if envelope["id"] != rid or envelope["device"] != cfg.device or envelope["expires_at"] < time.time():
                raise Refused("This approval has expired or is for something else. Nothing ran.")
            runner.preflight(envelope)
            # Used up before it starts, so a retry, a double tap or a crash can't run it twice.
            if not store.move(rid, "pending", "running"):
                raise Refused("This approval was already used. Nothing ran.")
        except Refused as exc:
            store.audit("refused", rid, reason=str(exc))
            raise
        if envelope["show"]:
            live.start(rid)
        store.audit("started", rid, argv=envelope["argv"], cwd=envelope["cwd"], digest=digest(row["envelope"]).hex(),
                    passkey=body.credential["id"])
        try:
            code, output, ms = runner.run(envelope)
        except OSError as exc:
            code, output, ms = 126, f"{type(exc).__name__}: {exc.strerror}", 0.0
        state = "done" if code == 0 else "failed"
        if state == "failed":
            live.stop(rid)
        store.finish(rid, state, code, output, say(envelope, code, output), ms)
        store.audit("finished", rid, state=state, exit_code=code, run_ms=round(ms, 1))
        return view(store.get_request(rid))

    @app.get("/v1/requests/{rid}/preview", dependencies=[Depends(session)])
    def live_view(rid: str) -> Response:
        """200 with a frame, 204 while the window is still opening, 410 once the view has ended."""
        if not live.is_open(rid):
            return Response(status_code=410)
        app_path = json.loads(load(rid)["envelope"])["show"]
        image, first = live.frame(rid, app_path)
        if first:
            store.audit("previewed", rid, app=app_path)
        return Response(image, media_type="image/jpeg") if image else Response(status_code=204)

    @app.get("/v1/audit", dependencies=[Depends(session)])
    def audit() -> dict[str, Any]:
        rows = store.all("SELECT ts, event, request_id, detail FROM audit ORDER BY seq DESC LIMIT 50")
        return {"intact": store.audit_intact(), "events": [dict(r) | {"detail": json.loads(r["detail"])} for r in rows]}

    return app
