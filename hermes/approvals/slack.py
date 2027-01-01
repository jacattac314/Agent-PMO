"""Slack Block Kit approval cards and HMAC-verified single-use interactive callbacks."""

from __future__ import annotations

import base64
import hashlib
import hmac
import json
import os
import re
import secrets
import tempfile
import threading
import time
from collections.abc import Callable
from pathlib import Path
from typing import Any

try:
    import fcntl
except ImportError:  # pragma: no cover - non-POSIX fallback
    fcntl = None  # type: ignore[assignment]

from hermes.approvals.decision import DecisionError, approve_and_merge_task, discard_task_branch
from hermes.kernel.redaction import redact_text
from hermes.policy.actions import is_agent_or_automation_actor

_VALID_ACTIONS = frozenset({"approve", "discard"})
_COMMIT_SHA_RE = re.compile(r"^[0-9a-fA-F]{40,64}$")
_DIGITS_RE = re.compile(r"^\d+$")
_CHALLENGE_DOMAIN = b"hermes-slack-challenge:v1:"
_MEM_NONCE_LOCK = threading.Lock()


class SlackNonceStore:
    """Durable, lock-serialized single-use nonce store pruning only expired entries."""

    def __init__(self, path: Path | str) -> None:
        self.path = Path(path).expanduser().resolve()
        self._lock_path = self.path.parent / f".{self.path.name}.lock"
        self._tlock = threading.Lock()

    def consume(self, nonce: str, exp: int, *, now: int | None = None) -> bool:
        """Atomically record `nonce` with expiry `exp`. Returns False if already consumed."""
        cur = int(time.time()) if now is None else int(now)
        with self._tlock:
            self.path.parent.mkdir(parents=True, exist_ok=True)
            with self._lock_path.open("a+", encoding="utf-8") as lfh:
                if fcntl is not None:
                    fcntl.flock(lfh.fileno(), fcntl.LOCK_EX)
                try:
                    data: dict[str, int] = {}
                    if self.path.is_file():
                        try:
                            raw = json.loads(self.path.read_text(encoding="utf-8"))
                            if isinstance(raw, dict):
                                data = {
                                    str(k): int(v)
                                    for k, v in raw.items()
                                    if isinstance(v, int) and not isinstance(v, bool) and int(v) >= cur
                                }
                        except (OSError, json.JSONDecodeError, ValueError):
                            data = {}
                    if nonce in data:
                        return False
                    data[nonce] = max(int(exp), cur + 60)
                    payload = json.dumps(data, sort_keys=True) + "\n"
                    fd, tmp = tempfile.mkstemp(prefix=".nonces-", suffix=".tmp", dir=str(self.path.parent))
                    try:
                        with os.fdopen(fd, "w", encoding="utf-8") as fh:
                            fh.write(payload)
                            fh.flush()
                            os.fsync(fh.fileno())
                        os.replace(tmp, self.path)
                    except Exception:
                        try:
                            os.unlink(tmp)
                        except OSError:
                            pass
                        raise
                    return True
                finally:
                    if fcntl is not None:
                        fcntl.flock(lfh.fileno(), fcntl.LOCK_UN)


def verify_slack_signature(
    signing_secret: str,
    timestamp: str,
    raw_body: str | bytes,
    signature: str,
    *,
    now: int | None = None,
    max_skew_seconds: int = 300,
) -> bool:
    """Verify a Slack `v0` request signature over raw bytes with replay-window protection."""
    if not signing_secret or not timestamp or not signature:
        return False
    raw_ts = str(timestamp).strip()
    if not _DIGITS_RE.fullmatch(raw_ts):
        return False
    ts = int(raw_ts)
    cur = int(time.time()) if now is None else int(now)
    if abs(cur - ts) > max(1, int(max_skew_seconds)):
        return False
    body_bytes = raw_body if isinstance(raw_body, bytes) else str(raw_body).encode("utf-8")
    basestring = b"v0:" + raw_ts.encode("ascii") + b":" + body_bytes
    expected = "v0=" + hmac.new(signing_secret.encode("utf-8"), basestring, hashlib.sha256).hexdigest()
    return hmac.compare_digest(expected, str(signature).strip())


def sign_challenge_token(
    secret: str,
    *,
    task_id: str,
    verified_commit: str,
    action: str,
    repo: str = "",
    base_branch: str = "",
    ttl_seconds: int = 900,
    now: int | None = None,
) -> str:
    """Mint a domain-separated, time-bounded, single-use HMAC challenge token."""
    if not secret:
        raise ValueError("signing secret is required")
    clean_action = (action or "").strip().lower()
    if clean_action not in _VALID_ACTIONS:
        raise ValueError(f"invalid Slack challenge action '{action}'")
    clean_sha = str(verified_commit or "").strip()
    if clean_action == "approve" and not _COMMIT_SHA_RE.fullmatch(clean_sha):
        raise ValueError("approve Slack challenge requires a pinned 40-64 char hex verified_commit")
    cur = int(time.time()) if now is None else int(now)
    claims: dict[str, Any] = {
        "task_id": str(task_id).strip(),
        "verified_commit": clean_sha,
        "action": clean_action,
        "nonce": secrets.token_hex(12),
        "exp": cur + max(30, int(ttl_seconds)),
    }
    if (repo or "").strip():
        claims["repo"] = str(repo).strip()
    if (base_branch or "").strip():
        claims["base_branch"] = str(base_branch).strip()
    raw = json.dumps(claims, separators=(",", ":"), sort_keys=True).encode("utf-8")
    b64 = base64.urlsafe_b64encode(raw).decode("ascii").rstrip("=")
    sig = hmac.new(secret.encode("utf-8"), _CHALLENGE_DOMAIN + b64.encode("ascii"), hashlib.sha256).hexdigest()
    return f"v1.{b64}.{sig}"


def verify_challenge_token(
    secret: str,
    token: str,
    *,
    now: int | None = None,
) -> dict[str, Any]:
    """Verify domain-separated HMAC signature, claims, and expiry without consuming the nonce."""
    if not secret or not token:
        raise DecisionError(403, "missing Slack signing secret or challenge token")
    parts = str(token).strip().split(".")
    if len(parts) != 3 or parts[0] != "v1":
        raise DecisionError(400, "malformed Slack challenge token")
    _, b64, got_sig = parts
    expected_sig = hmac.new(secret.encode("utf-8"), _CHALLENGE_DOMAIN + b64.encode("ascii"), hashlib.sha256).hexdigest()
    if not hmac.compare_digest(expected_sig, got_sig):
        raise DecisionError(403, "invalid Slack challenge signature")
    pad = "=" * (-len(b64) % 4)
    try:
        claims = json.loads(base64.urlsafe_b64decode(b64 + pad).decode("utf-8"))
    except Exception as exc:
        raise DecisionError(400, f"corrupt Slack challenge payload: {exc}") from exc
    if not isinstance(claims, dict):
        raise DecisionError(400, "invalid Slack challenge claims")
    cur = int(time.time()) if now is None else int(now)
    exp = claims.get("exp")
    if not isinstance(exp, int) or isinstance(exp, bool) or cur > exp:
        raise DecisionError(403, "Slack approval challenge has expired")
    action = claims.get("action")
    if action not in _VALID_ACTIONS or not claims.get("task_id") or not claims.get("nonce"):
        raise DecisionError(400, "incomplete Slack challenge claims")
    if action == "approve" and not _COMMIT_SHA_RE.fullmatch(str(claims.get("verified_commit") or "").strip()):
        raise DecisionError(400, "Slack approve challenge missing pinned verified_commit")
    return claims


def build_slack_approval_card(
    run_summary: dict[str, Any],
    *,
    signing_secret: str,
    ttl_seconds: int = 900,
) -> dict[str, Any]:
    """Build a Slack Block Kit approval card with signed single-use Approve & Merge / Discard buttons."""
    task_id = str(run_summary.get("task_id") or "").strip()
    title = redact_text(str(run_summary.get("title") or task_id))[:140]
    repo = str(run_summary.get("repo") or "").strip()
    base_branch = str(run_summary.get("base_branch") or "main").strip()
    branch = str(run_summary.get("branch") or "").strip()
    v_sha = str(run_summary.get("verified_commit") or "").strip()
    agent = str(run_summary.get("agent") or "exec").strip()
    diff_stat = redact_text(str(run_summary.get("diff_stat") or "(no diff summary)")).strip()[:600]

    approve_tok = sign_challenge_token(
        signing_secret, task_id=task_id, verified_commit=v_sha, action="approve",
        repo=repo, base_branch=base_branch, ttl_seconds=ttl_seconds,
    )
    discard_tok = sign_challenge_token(
        signing_secret, task_id=task_id, verified_commit=v_sha, action="discard",
        repo=repo, base_branch=base_branch, ttl_seconds=ttl_seconds,
    )
    repo_label = repo or "unknown"
    return {
        "text": f"Hermes Verified Run Ready: {task_id} ({repo_label})",
        "blocks": [
            {"type": "header", "text": {"type": "plain_text", "text": f"Hermes Verified: {title}"[:150]}},
            {
                "type": "section",
                "fields": [
                    {"type": "mrkdwn", "text": f"*Task ID:*\n`{task_id}`"},
                    {"type": "mrkdwn", "text": f"*Repository:*\n`{repo_label}` (`{base_branch}`)"},
                    {"type": "mrkdwn", "text": f"*Pinned Commit:*\n`{v_sha[:12] or '-'}`"},
                    {"type": "mrkdwn", "text": f"*Agent:*\n`{agent}`"},
                ],
            },
            {"type": "section", "text": {"type": "mrkdwn", "text": f"*Branch:* `{branch or '-'}`\n```{diff_stat}```"}},
            {
                "type": "actions",
                "block_id": f"hermes_decision_{task_id}",
                "elements": [
                    {
                        "type": "button", "action_id": "hermes_approve", "style": "primary",
                        "text": {"type": "plain_text", "text": "Approve & Merge"}, "value": approve_tok,
                    },
                    {
                        "type": "button", "action_id": "hermes_discard", "style": "danger",
                        "text": {"type": "plain_text", "text": "Discard Branch"}, "value": discard_tok,
                    },
                ],
            },
        ],
    }


def _extract_verified_human_actor(payload: dict[str, Any]) -> str:
    if payload.get("bot_id"):
        raise DecisionError(403, "Slack bot/app actors cannot authorize human-gated actions")
    user = payload.get("user") if isinstance(payload.get("user"), dict) else {}
    if user.get("is_bot") or user.get("is_app_user"):
        raise DecisionError(403, "Slack bot/app user cannot authorize human-gated actions")
    candidates = [str(user.get(k) or "").strip() for k in ("username", "name", "id")]
    non_empty = [c for c in candidates if c]
    if not non_empty:
        raise DecisionError(403, "Slack actor 'unknown' cannot authorize human-gated actions")
    for cand in non_empty:
        if is_agent_or_automation_actor(cand):
            raise DecisionError(403, f"Slack actor '{cand}' cannot authorize human-gated actions")
    return non_empty[0]


def _consume_nonce(seen_nonces: SlackNonceStore | dict[str, int] | set[str], nonce: str, exp: int, now: int) -> bool:
    if isinstance(seen_nonces, SlackNonceStore):
        return seen_nonces.consume(nonce, exp, now=now)
    with _MEM_NONCE_LOCK:
        if isinstance(seen_nonces, dict):
            expired = [k for k, v in seen_nonces.items() if v < now]
            for k in expired:
                del seen_nonces[k]
            if nonce in seen_nonces:
                return False
            seen_nonces[nonce] = exp
            return True
        if nonce in seen_nonces:
            return False
        seen_nonces.add(nonce)
        return True


def handle_slack_interaction(
    payload: dict[str, Any],
    *,
    signing_secret: str,
    seen_nonces: SlackNonceStore | dict[str, int] | set[str],
    repo_path: Path | None,
    ontology_path: Path,
    ledger_path: Path,
    repo_resolver: Callable[[str | None], Path] | None = None,
    now: int | None = None,
) -> dict[str, Any]:
    """Process a signed Slack Block Kit button callback and execute the governed decision."""
    if not isinstance(payload, dict):
        raise DecisionError(400, "Slack interaction payload must be a JSON object")
    ptype = payload.get("type")
    if ptype is not None and ptype != "block_actions":
        raise DecisionError(400, f"unsupported Slack interaction type '{ptype}'")
    actions = payload.get("actions")
    if not isinstance(actions, list) or not actions or not isinstance(actions[0], dict):
        raise DecisionError(400, "missing Slack interaction action payload")
    token = str(actions[0].get("value") or "").strip()
    claims = verify_challenge_token(signing_secret, token, now=now)
    actor = _extract_verified_human_actor(payload)

    cur = int(time.time()) if now is None else int(now)
    nonce = str(claims["nonce"])
    exp = int(claims["exp"])
    if not _consume_nonce(seen_nonces, nonce, exp, cur):
        raise DecisionError(409, "Slack approval challenge has already been consumed")

    task_id = str(claims["task_id"])
    action = str(claims["action"])
    expected_sha = str(claims.get("verified_commit") or "").strip()
    expected_repo = str(claims.get("repo") or "").strip()
    expected_base_branch = str(claims.get("base_branch") or "").strip()

    if action == "approve":
        res = approve_and_merge_task(
            repo_path, ontology_path, ledger_path, task_id,
            actor=actor, source_label="Slack", repo_resolver=repo_resolver,
            expected_verified_commit=expected_sha, expected_repo=expected_repo, expected_base_branch=expected_base_branch,
        )
        msg = f"Approved & Merged `{task_id}` into `{res['base_branch']}` (`{res['commit_sha'][:12]}`) by `{actor}` via Slack."
    else:
        res = discard_task_branch(
            repo_path, ontology_path, ledger_path, task_id,
            actor=actor, source_label="Slack", repo_resolver=repo_resolver, expected_repo=expected_repo,
        )
        msg = f"Discarded `{task_id}` (deleted `{res['branch']}`) by `{actor}` via Slack."

    return {
        "result": res,
        "response": {
            "replace_original": True,
            "text": msg,
            "blocks": [{"type": "section", "text": {"type": "mrkdwn", "text": msg}}],
        },
    }
