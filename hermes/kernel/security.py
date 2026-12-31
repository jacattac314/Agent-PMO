"""Authentication, HttpOnly session signing, CSRF Origin checks, and CSP helpers."""

from __future__ import annotations

import base64
import hashlib
import hmac
import json
import secrets
import time
from typing import Any, Iterable


PREVIEW_CSP = (
    "default-src 'none'; "
    "img-src 'self' data:; "
    "style-src 'self' 'unsafe-inline'; "
    "font-src 'self'; "
    "sandbox; "
    "frame-ancestors 'none'; "
    "base-uri 'none';"
)


def verify_bearer_token(
    authorization_header: str | None,
    expected_token: str | None,
) -> tuple[bool, int, str]:
    """Constant-time Bearer token check. Returns (ok, http_status, reason)."""
    expected = (expected_token or "").strip()
    if not expected:
        return False, 503, "authentication token not configured"
    header = (authorization_header or "").strip()
    if not header.lower().startswith("bearer "):
        return False, 401, "missing Bearer token"
    provided = header[7:].strip()
    if not provided or not hmac.compare_digest(provided.encode("utf-8"), expected.encode("utf-8")):
        return False, 401, "invalid Bearer token"
    return True, 200, "ok"


def check_csrf_origin(
    *,
    method: str,
    origin_header: str | None,
    allowed_origins: Iterable[str],
    has_bearer_auth: bool = False,
) -> tuple[bool, str]:
    """Reject cross-site state-changing requests based on Origin header."""
    if method.upper() in ("GET", "HEAD", "OPTIONS"):
        return True, "safe method"
    if has_bearer_auth and not origin_header:
        return True, "non-browser bearer client"
    if not origin_header:
        return False, "missing Origin header on state-changing request"
    allowed = {o.rstrip("/").lower() for o in allowed_origins if o}
    origin_norm = origin_header.rstrip("/").lower()
    if origin_norm in allowed:
        return True, "ok"
    return False, f"disallowed Origin '{origin_header}'"


class SessionManager:
    """Issues and verifies HMAC-SHA256 signed HttpOnly operator session cookies."""

    COOKIE_NAME = "hermes_session"

    def __init__(self, *, access_token: str, secret_key: str | None = None, ttl_seconds: int = 86400) -> None:
        self.access_token = access_token
        self.secret_key = (secret_key or secrets.token_hex(32)).encode("utf-8")
        self.ttl_seconds = ttl_seconds

    def unlock(self, provided_token: str, *, actor: str = "operator") -> str | None:
        if not self.access_token:
            return None
        if not hmac.compare_digest(provided_token.encode("utf-8"), self.access_token.encode("utf-8")):
            return None
        payload = {"actor": actor, "exp": int(time.time()) + self.ttl_seconds, "nonce": secrets.token_hex(8)}
        raw = base64.urlsafe_b64encode(json.dumps(payload, separators=(",", ":")).encode("utf-8")).decode("ascii")
        sig = hmac.new(self.secret_key, raw.encode("ascii"), hashlib.sha256).hexdigest()
        return f"{raw}.{sig}"

    def verify_cookie(self, cookie_value: str | None, *, now: int | None = None) -> dict[str, str] | None:
        if not cookie_value or "." not in cookie_value:
            return None
        raw, sig = cookie_value.rsplit(".", 1)
        expected = hmac.new(self.secret_key, raw.encode("ascii"), hashlib.sha256).hexdigest()
        if not hmac.compare_digest(sig.encode("ascii"), expected.encode("ascii")):
            return None
        try:
            payload = json.loads(base64.urlsafe_b64decode(raw.encode("ascii")).decode("utf-8"))
        except Exception:
            return None
        current = int(time.time()) if now is None else now
        if int(payload.get("exp", 0)) < current:
            return None
        return {"actor": str(payload.get("actor", "operator"))}


_LOOPBACK_HOSTS = frozenset({"127.0.0.1", "::1", "localhost"})


def extract_tailscale_identity(
    headers: dict[str, str] | Any,
    client_host: str | None,
) -> str | None:
    """Read `Tailscale-User-Login` ONLY when proxied directly from local Tailscale Serve loopback.

    Never trust Tailscale identity headers from non-loopback peers (prevents header spoofing).
    """
    host = (client_host or "").strip().lower()
    if host not in _LOOPBACK_HOSTS:
        return None
    login = ""
    if hasattr(headers, "get"):
        login = str(headers.get("tailscale-user-login") or headers.get("Tailscale-User-Login") or "").strip()
    return login or None


def is_secure_request(
    *,
    scheme: str = "http",
    forwarded_proto: str | None = None,
    force_secure_env: str | None = None,
) -> bool:
    """Return True when cookies should be marked `Secure` (HTTPS, Tailscale Serve TLS, or explicit env)."""
    if (force_secure_env or "").strip() in {"1", "true", "yes"}:
        return True
    if (scheme or "").strip().lower() == "https":
        return True
    proto = (forwarded_proto or "").split(",")[0].strip().lower()
    return proto == "https"


def compute_approval_challenge(
    *,
    approval_id: str,
    job_id: str,
    action: str,
    project: str,
    device: str,
    payload_hash: str,
    expires_at: str,
) -> str:
    """Compute a deterministic SHA-256 challenge binding a WebAuthn/Passkey signature to exact approval scope."""
    canonical = "|".join(
        (approval_id, job_id, action, project, device, payload_hash, expires_at)
    )
    return hashlib.sha256(canonical.encode("utf-8")).hexdigest()

