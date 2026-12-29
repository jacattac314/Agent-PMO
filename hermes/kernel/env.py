"""Canonical environment sanitization for confined subprocesses (ADR 0002).

Strips metered provider API keys and Hermes internal tokens so agent runs and
trusted checks never accidentally bill metered APIs or read host credentials.
"""

from __future__ import annotations

import os
from pathlib import Path

STRIPPED_API_KEY_VARS: tuple[str, ...] = (
    "ANTHROPIC_API_KEY",
    "OPENAI_API_KEY",
    "GEMINI_API_KEY",
    "GOOGLE_API_KEY",
    "CLAUDE_API_KEY",
    "XAI_API_KEY",
)

HERMES_SECRET_VARS: tuple[str, ...] = (
    "ASANA_ACCESS_TOKEN",
    "HERMES_ACCESS_TOKEN",
    "NODE_AUTH_TOKEN",
    "NTFY_AUTH_TOKEN",
    "GH_TOKEN",
    "GITHUB_TOKEN",
    "HERMES_GITHUB_READONLY_TOKEN",
)

STRIP_ENV_KEYS: frozenset[str] = frozenset((*STRIPPED_API_KEY_VARS, *HERMES_SECRET_VARS))


def clean_env(base_env: dict[str, str] | None = None) -> dict[str, str]:
    """Return an environment without metered provider API keys or Hermes secrets."""
    env = dict(os.environ if base_env is None else base_env)
    for var in STRIP_ENV_KEYS:
        env.pop(var, None)
    return env


def clean_subprocess_env(base_env: dict[str, str] | None = None) -> dict[str, str]:
    """Return a sanitized environment with standard user-bin PATH entries for subprocesses."""
    env = clean_env(base_env)
    path_parts = [
        str(Path.home() / ".local" / "bin"),
        "/opt/homebrew/bin",
        "/usr/local/bin",
        env.get("PATH", ""),
    ]
    env["PATH"] = ":".join(p for p in path_parts if p)
    env["PYTHONDONTWRITEBYTECODE"] = "1"
    return env
