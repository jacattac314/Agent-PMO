"""Secret and private-path redaction utilities for logs, evidence, traces, and alerts."""

from __future__ import annotations

import re
from typing import Any, Iterable

_SECRET_PATTERNS: tuple[tuple[re.Pattern[str], str], ...] = (
    (re.compile(r"-----BEGIN [A-Z0-9 ]+ PRIVATE KEY-----[\s\S]*?-----END [A-Z0-9 ]+ PRIVATE KEY-----"), "[REDACTED_PRIVATE_KEY]"),
    (re.compile(r"(?i)(authorization\s*:\s*bearer\s+)([^\s'\"`]+)"), r"\1[REDACTED]"),
    (re.compile(r"(?i)\b(bearer\s+)([A-Za-z0-9._\-+/=]{8,})"), r"\1[REDACTED]"),
    (re.compile(r"\b(sk-(?:proj-|ant-)?[A-Za-z0-9_\-]{12,})\b"), "[REDACTED_API_KEY]"),
    (re.compile(r"\b(gh[pousr]_[A-Za-z0-9]{16,}|github_pat_[A-Za-z0-9_]{20,})\b"), "[REDACTED_GH_TOKEN]"),
    (re.compile(r"\b(AIza[0-9A-Za-z_\-]{20,})\b"), "[REDACTED_GOOGLE_KEY]"),
    (re.compile(r"\b(AKIA[0-9A-Z]{16})\b"), "[REDACTED_AWS_KEY]"),
    (re.compile(r"\b(tskey-(?:auth|api|client|ephemeral)-[A-Za-z0-9\-]{12,})\b"), "[REDACTED_TS_KEY]"),
    (re.compile(r"\b(xox[baprs]-[0-9A-Za-z\-]{12,})\b"), "[REDACTED_SLACK_TOKEN]"),
    (re.compile(r"\b((?:sk|rk)_(?:live|test)_[0-9A-Za-z]{16,})\b"), "[REDACTED_STRIPE_KEY]"),
    (re.compile(r"\b(eyJ[A-Za-z0-9_\-]{10,}\.eyJ[A-Za-z0-9_\-]{10,}\.[A-Za-z0-9_\-]{10,})\b"), "[REDACTED_JWT]"),
    (re.compile(r"((?:postgres(?:ql)?|mysql|mongodb(?:\+srv)?|redis|amqp)://)([^:\s/@]+:[^@\s/]+)(@)"), r"\1[REDACTED]\3"),
    (re.compile(r"(?i)((?:api[_-]?key|access[_-]?token|auth[_-]?token|secret|password|passwd|node_auth_token)\s*[=:]\s*['\"]?)([^\s'\",;}{]+)"), r"\1[REDACTED]"),
)

_PATH_PATTERNS: tuple[tuple[re.Pattern[str], str], ...] = (
    (re.compile(r"/Users/[A-Za-z0-9._\-]+/"), "~/"),
    (re.compile(r"/home/[A-Za-z0-9._\-]+/"), "~/"),
    (re.compile(r"[A-Za-z]:\\Users\\[A-Za-z0-9._\-]+\\"), r"~\\"),
    (re.compile(r"\b(?!<)[A-Za-z0-9][A-Za-z0-9\-]{1,}\.[A-Za-z0-9][A-Za-z0-9\-]{1,}\.ts\.net\b"), "<redacted>.ts.net"),
)

# Keys whose values must never appear raw in telemetry or published evidence.
SENSITIVE_KEYS = frozenset(
    {
        "prompt",
        "raw_prompt",
        "raw_output",
        "authorization",
        "token",
        "api_key",
        "secret",
        "password",
        "cookie",
        "node_auth_token",
    }
)


def redact_text(text: str, extra_secrets: Iterable[str] = ()) -> str:
    """Scrub credentials, bearer tokens, and private home directories from text."""
    if not text:
        return text
    cleaned = text
    for secret in extra_secrets:
        if secret and len(secret) >= 4:
            cleaned = cleaned.replace(secret, "[REDACTED]")
    for pattern, replacement in _SECRET_PATTERNS:
        cleaned = pattern.sub(replacement, cleaned)
    for pattern, replacement in _PATH_PATTERNS:
        cleaned = pattern.sub(replacement, cleaned)
    return cleaned


def bound_text(text: str, max_chars: int = 2000) -> str:
    """Truncate text cleanly to a bounded length."""
    if max_chars <= 0:
        return ""
    if len(text) <= max_chars:
        return text
    overflow = len(text) - max_chars
    return f"{text[:max_chars]}... [truncated {overflow} chars]"


def redact_structure(
    value: Any,
    *,
    extra_secrets: Iterable[str] = (),
    strip_sensitive_keys: bool = False,
    max_str_chars: int | None = None,
) -> Any:
    """Recursively redact strings inside dicts, lists, and tuples."""
    secrets = tuple(s for s in extra_secrets if s)
    if isinstance(value, str):
        redacted = redact_text(value, secrets)
        return bound_text(redacted, max_str_chars) if max_str_chars is not None else redacted
    if isinstance(value, dict):
        out: dict[str, Any] = {}
        for k, v in value.items():
            key_str = str(k)
            if strip_sensitive_keys and key_str.lower() in SENSITIVE_KEYS:
                out[key_str] = "[OMITTED]"
            else:
                out[key_str] = redact_structure(
                    v,
                    extra_secrets=secrets,
                    strip_sensitive_keys=strip_sensitive_keys,
                    max_str_chars=max_str_chars,
                )
        return out
    if isinstance(value, list):
        return [
            redact_structure(
                item,
                extra_secrets=secrets,
                strip_sensitive_keys=strip_sensitive_keys,
                max_str_chars=max_str_chars,
            )
            for item in value
        ]
    if isinstance(value, tuple):
        return [
            redact_structure(
                item,
                extra_secrets=secrets,
                strip_sensitive_keys=strip_sensitive_keys,
                max_str_chars=max_str_chars,
            )
            for item in value
        ]
    return value
