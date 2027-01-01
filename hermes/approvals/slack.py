"""Slack Block Kit approval cards and HMAC-verified single-use interactive callbacks."""

from __future__ import annotations

import base64
import hashlib
import hmac
import json
import secrets
import time
from collections.abc import Callable
from pathlib import Path
from typing import Any

from hermes.approvals.decision import DecisionError, approve_and_merge_task, discard_task_branch
from hermes.kernel.ontology import OntologyStore
from hermes.kernel.redaction import redact_text
from hermes.policy.actions import is_agent_or_automation_actor

_VALID_ACTIONS = frozenset({"approve", "discard"})


def verify_slack_signature(
    signing_secret: str,
    timestamp: str,
    raw_body: str | bytes,
    signature: str,
    *,
    now: int | None = None,
    max_skew_seconds: int = 300,
) -> bool:
    """Verify a Slack `v0` request signature with replay-window protection (fail-closed)."""
    if not signing_secret or not timestamp or not signature:
        return False
    try:
        ts = int(str(timestamp).strip())
    except ValueError:
        return False
    cur = int(time.time()) if now is None else int(now)
    if abs(cur - ts) > max(1, int(max_skew_seconds)):
        return False
    body_str = raw_body.decode("utf-8", errors="replace") if isinstance(raw_body, bytes) else str(raw_body)
    basestring = f"v0:{ts}:{body_str}".encode("utf-8")
    expected = "v0=" + hmac.new(signing_secret.encode("utf-8"), basestring, hashlib.sha256).hexdigest()
    return hmac.compare_digest(expected, str(signature).strip())


def sign_challenge_token(
    secret: str,
    *,
    task_id: str,
    verified_commit: str,
    action: str,
    ttl_seconds: int = 900,
    now: int | None = None,
) -> str:
    """Mint a signed, time-bounded, single-use HMAC challenge token bound to task_id + verified_commit."""
    if not secret:
        raise ValueError("signing secret is required")
    clean_action = (action or "").strip().lower()
    if clean_action not in _VALID_ACTIONS:
        raise ValueError(f"invalid Slack challenge action '{action}'")
    cur = int(time.time()) if now is None else int(now)
    claims = {
        "task_id": str(task_id).strip(),
        "verified_commit": str(verified_commit).strip(),
        "action": clean_action,
        "nonce": secrets.token_hex(12),
        "exp": cur + max(30, int(ttl_seconds)),
    }
    raw = json.dumps(claims, separators=(",", ":"), sort_keys=True).encode("utf-8")
    b64 = base64.urlsafe_b64encode(raw).decode("ascii").rstrip("=")
    sig = hmac.new(secret.encode("utf-8"), b64.encode("ascii"), hashlib.sha256).hexdigest()
    return f"v1.{b64}.{sig}"


def verify_challenge_token(
    secret: str,
    token: str,
    *,
    now: int | None = None,
) -> dict[str, Any]:
    """Verify HMAC signature and expiry of a challenge token without consuming its nonce."""
    if not secret or not token:
        raise DecisionError(403, "missing Slack signing secret or challenge token")
    parts = str(token).strip().split(".")
    if len(parts) != 3 or parts[0] != "v1":
        raise DecisionError(400, "malformed Slack challenge token")
    _, b64, got_sig = parts
    expected_sig = hmac.new(secret.encode("utf-8"), b64.encode("ascii"), hashlib.sha256).hexdigest()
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
    exp = int(claims.get("exp") or 0)
    if cur > exp:
        raise DecisionError(403, "Slack approval challenge has expired")
    if claims.get("action") not in _VALID_ACTIONS or not claims.get("task_id") or not claims.get("nonce"):
        raise DecisionError(400, "incomplete Slack challenge claims")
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
    repo = str(run_summary.get("repo") or "unknown").strip()
    base_branch = str(run_summary.get("base_branch") or "main").strip()
    branch = str(run_summary.get("branch") or "").strip()
    v_sha = str(run_summary.get("verified_commit") or "").strip()
    agent = str(run_summary.get("agent") or "exec").strip()
    diff_stat = redact_text(str(run_summary.get("diff_stat") or "(no diff summary)")).strip()[:600]

    approve_tok = sign_challenge_token(
        signing_secret, task_id=task_id, verified_commit=v_sha, action="approve", ttl_seconds=ttl_seconds
    )
    discard_tok = sign_challenge_token(
        signing_secret, task_id=task_id, verified_commit=v_sha, action="discard", ttl_seconds=ttl_seconds
    )

    return {
        "text": f"Hermes Verified Run Ready: {task_id} ({repo})",
        "blocks": [
            {"type": "header", "text": {"type": "plain_text", "text": f"Hermes Verified: {title}"[:150]}},
            {
                "type": "section",
                "fields": [
                    {"type": "mrkdwn", "text": f"*Task ID:*\n`{task_id}`"},
                    {"type": "mrkdwn", "text": f"*Repository:*\n`{repo}` (`{base_branch}`)"},
                    {"type": "mrkdwn", "text": f"*Pinned Commit:*\n`{v_sha[:12] or '-'}`"},
                    {"type": "mrkdwn", "text": f"*Agent:*\n`{agent}`"},
                ],
            },
            {
                "type": "section",
                "text": {"type": "mrkdwn", "text": f"*Branch:* `{branch or '-'}`\n```{diff_stat}```"},
            },
            {
                "type": "actions",
                "block_id": f"hermes_decision_{task_id}",
                "elements": [
                    {
                        "type": "button",
                        "action_id": "hermes_approve",
                        "style": "primary",
                        "text": {"type": "plain_text", "text": "Approve & Merge"},
                        "value": approve_tok,
                    },
                    {
                        "type": "button",
                        "action_id": "hermes_discard",
                        "style": "danger",
                        "text": {"type": "plain_text", "text": "Discard Branch"},
                        "value": discard_tok,
                    },
                ],
            },
        ],
    }


def _extract_slack_actor(payload: dict[str, Any]) -> str:
    user = payload.get("user") if isinstance(payload.get("user"), dict) else {}
    for key in ("username", "name", "id"):
        val = str(user.get(key) or "").strip()
        if val:
            return val
    return ""


def handle_slack_interaction(
    payload: dict[str, Any],
    *,
    signing_secret: str,
    seen_nonces: set[str],
    repo_path: Path | None,
    ontology_path: Path,
    ledger_path: Path,
    repo_resolver: Callable[[str | None], Path] | None = None,
    now: int | None = None,
) -> dict[str, Any]:
    """Process a signed Slack Block Kit button callback and execute the governed decision."""
    actions = payload.get("actions")
    if not isinstance(actions, list) or not actions or not isinstance(actions[0], dict):
        raise DecisionError(400, "missing Slack interaction action payload")
    token = str(actions[0].get("value") or "").strip()
    claims = verify_challenge_token(signing_secret, token, now=now)

    actor = _extract_slack_actor(payload)
    if not actor or is_agent_or_automation_actor(actor):
        raise DecisionError(403, f"Slack actor '{actor or 'unknown'}' cannot authorize human-gated actions")

    nonce = str(claims["nonce"])
    if nonce in seen_nonces:
        raise DecisionError(409, "Slack approval challenge has already been consumed")

    task_id = str(claims["task_id"])
    action = str(claims["action"])
    expected_sha = str(claims.get("verified_commit") or "").strip()

    if action == "approve" and expected_sha:
        ont = OntologyStore(ontology_path)
        verdict = ont.get_object(f"verdict:{task_id}")
        recorded_sha = str(((verdict or {}).get("properties") or {}).get("verified_commit") or "").strip()
        if recorded_sha and recorded_sha != expected_sha:
            raise DecisionError(409, "Slack challenge verified_commit does not match ontology verdict")

    # Consume nonce only after actor & pin checks pass, preventing unauthorized callers from burning a human's card.
    seen_nonces.add(nonce)
    if len(seen_nonces) > 10000:
        seen_nonces.clear()
        seen_nonces.add(nonce)

    if action == "approve":
        res = approve_and_merge_task(
            repo_path,
            ontology_path,
            ledger_path,
            task_id,
            actor=actor,
            source_label="Slack",
            repo_resolver=repo_resolver,
        )
        msg = (
            f"Approved & Merged `{task_id}` into `{res['base_branch']}` "
            f"(`{res['commit_sha'][:12]}`) by `{actor}` via Slack."
        )
    else:
        res = discard_task_branch(
            repo_path,
            ontology_path,
            ledger_path,
            task_id,
            actor=actor,
            source_label="Slack",
            repo_resolver=repo_resolver,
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
