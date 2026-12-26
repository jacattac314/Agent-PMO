"""Worktree OS/process sandbox wrapper (Anthropic Sandbox Runtime `srt` + macOS Seatbelt).

ADR 0004 defense-in-depth: a git worktree isolates tracked files, not host
credentials or network egress. Wrapping CLI agents and agent-edited test
commands in `srt` (`@anthropic-ai/sandbox-runtime`) or macOS `sandbox-exec`
confines filesystem writes to the active worktree + `/tmp`, denies reads of
host secrets (`~/.ssh`, `~/.aws`, `~/.hermes_node_token`, `**/.env*`), and
enforces explicit domain allowlists (default air-gapped for test checks).
"""

from __future__ import annotations

import json
import os
import platform
import shutil
import tempfile
from dataclasses import dataclass
from pathlib import Path
from typing import Any

VALID_SANDBOX_MODES = frozenset({"off", "best_effort", "strict"})

DEFAULT_DENY_READ_PATHS: tuple[str, ...] = (
    "~/.ssh",
    "~/.aws",
    "~/.gnupg",
    "~/.hermes_node_token",
    "~/.hermes-pmo",
    "~/.overseer",
    "~/.config/gh",
    "**/.env",
    "**/.env.*",
)

_DENY_READ_FILE_PATHS: frozenset[str] = frozenset({"~/.hermes_node_token"})


def _claude_deny_read_rules(paths: tuple[str, ...]) -> list[str]:
    rules: list[str] = []
    for p in paths:
        if "*" in p or p in _DENY_READ_FILE_PATHS:
            rules.append(f"Read({p})")
        else:
            rules.append(f"Read({p}/**)")
    return rules


# Claude Code and Codex start the same OS sandboxes around the commands they run, so they need no wrapper. These
# arguments switch that on and stop the owner's settings, or files an agent left in the copy, from switching it off.
# Claude refuses to run on a machine without a sandbox, and Codex brings its own. tests/test_agent_confinement.py attacks
# the real programs with these arguments.
CLAUDE_CONFINED: tuple[str, ...] = (
    "--setting-sources=",
    "--strict-mcp-config",
    "--settings",
    json.dumps(
        {
            "sandbox": {
                "enabled": True,
                "failIfUnavailable": True,
                "allowUnsandboxedCommands": False,
                "network": {"allowedDomains": []},
            },
            "permissions": {"deny": _claude_deny_read_rules(DEFAULT_DENY_READ_PATHS)},
        },
        separators=(",", ":"),
    ),
    # Without settings files Claude does not load these by itself.
    "--append-system-prompt",
    "Before you start, read CLAUDE.md and AGENTS.md in this folder if they exist, and follow them.",
)
CODEX_CONFINED: tuple[str, ...] = (
    "--ignore-user-config",
    "--sandbox",
    "workspace-write",
    "-c",
    'approval_policy="never"',
    "-c",
    "sandbox_workspace_write.network_access=false",
    "-c",
    "sandbox_workspace_write.writable_roots=[]",
)


# Set for a confined command. No system starts a sandbox inside another, so what that command runs stays in the one it has.
INSIDE = "HERMES_INSIDE_SANDBOX"


class SandboxUnavailableError(RuntimeError):
    """Raised in `strict` sandbox mode when no supported OS sandbox runtime is installed."""


@dataclass(frozen=True)
class SandboxPolicy:
    """Declarative filesystem and network sandbox policy for a single worktree execution."""

    worktree_path: Path
    mode: str = "best_effort"
    allow_network_domains: tuple[str, ...] = ()
    deny_network_domains: tuple[str, ...] = ()
    deny_read_paths: tuple[str, ...] = DEFAULT_DENY_READ_PATHS
    extra_allow_write_paths: tuple[str, ...] = ()
    allow_tmp: bool = True

    def normalized_mode(self) -> str:
        raw = (self.mode or "best_effort").strip().lower()
        return raw if raw in VALID_SANDBOX_MODES else "strict"


def resolve_sandbox_mode(explicit_mode: str | None = None) -> str:
    """Resolve sandbox mode from explicit arg or `HERMES_SANDBOX_MODE` env var."""
    raw = explicit_mode if explicit_mode is not None else os.environ.get("HERMES_SANDBOX_MODE", "best_effort")
    norm = (raw or "best_effort").strip().lower()
    if norm not in VALID_SANDBOX_MODES:
        # Fail closed on unrecognized sandbox configuration.
        return "strict"
    return norm


def build_srt_settings(policy: SandboxPolicy) -> dict[str, Any]:
    """Build an Anthropic Sandbox Runtime (`srt --settings`) JSON configuration."""
    wt_resolved = str(Path(policy.worktree_path).resolve(strict=False))
    allow_write = [wt_resolved]
    if policy.allow_tmp:
        allow_write.append("/tmp")
    for extra in policy.extra_allow_write_paths:
        if extra:
            allow_write.append(str(Path(os.path.expanduser(extra)).resolve(strict=False)))

    return {
        "network": {
            "allowedDomains": list(policy.allow_network_domains),
            "deniedDomains": list(policy.deny_network_domains),
        },
        "filesystem": {
            "denyRead": list(policy.deny_read_paths),
            "allowWrite": allow_write,
            "denyWrite": [],
        },
    }


def _escape_seatbelt_path(path_str: str) -> str:
    return path_str.replace("\\", "\\\\").replace('"', '\\"')


def build_macos_seatbelt_profile(policy: SandboxPolicy) -> str:
    """Build a minimal macOS `sandbox-exec` Seatbelt profile for air-gapped worktree checks."""
    wt_resolved = _escape_seatbelt_path(str(Path(policy.worktree_path).resolve(strict=False)))
    lines = [
        "(version 1)",
        "(allow default)",
        "(deny network*)",
        # Tests start local servers.
        "(allow network-bind (local ip \"localhost:*\"))",
        "(allow network-inbound (local ip \"localhost:*\"))",
        # `remote ip`, not `local ip`: the latter matches every unconnected socket, so it would allow the whole internet.
        "(allow network-outbound (remote ip \"localhost:*\"))",
        "(deny file-write*)",
        # Git does not start without it.
        "(allow file-write* (literal \"/dev/null\"))",
        f'(allow file-write* (subpath "{wt_resolved}"))',
    ]
    if policy.allow_tmp:
        lines.append('(allow file-write* (subpath "/tmp"))')
        lines.append('(allow file-write* (subpath "/private/tmp"))')
    for extra in policy.extra_allow_write_paths:
        if extra:
            esc = _escape_seatbelt_path(str(Path(os.path.expanduser(extra)).resolve(strict=False)))
            lines.append(f'(allow file-write* (subpath "{esc}"))')
    # Later rules win. Hermes's own Git commands follow `.git`, and moving the folder away would allow a new one.
    lines.append(f'(deny file-write* (literal "{wt_resolved}/.git"))')
    lines.append(f'(deny file-write-unlink (literal "{wt_resolved}"))')
    deny_env = False
    for deny_raw in policy.deny_read_paths:
        if ".env" in deny_raw:
            deny_env = True
        if "*" in deny_raw:
            continue
        expanded = _escape_seatbelt_path(str(Path(os.path.expanduser(deny_raw)).resolve(strict=False)))
        lines.append(f'(deny file-read* (subpath "{expanded}"))')
    if deny_env:
        lines.append(r'(deny file-read* (regex #"/\.env(\.|$)"))')
    return "\n".join(lines) + "\n"


def detect_sandbox_runtime(
    *,
    which_fn: Any = None,
    system_name: str | None = None,
) -> dict[str, Any]:
    """Report which OS/process sandbox runtimes are available on this host."""
    which = which_fn or shutil.which
    sys_name = (system_name or platform.system()).lower()
    has_srt = bool(which("srt"))
    has_seatbelt = sys_name == "darwin" and bool(which("sandbox-exec"))
    has_bwrap = sys_name == "linux" and bool(which("bwrap"))
    preferred = "srt" if has_srt else ("seatbelt" if has_seatbelt else ("none"))
    return {
        "srt_available": has_srt,
        "seatbelt_available": has_seatbelt,
        "bwrap_available": has_bwrap,
        "preferred": preferred,
        "platform": sys_name,
    }


def wrap_command(
    argv: list[str],
    policy: SandboxPolicy,
    *,
    which_fn: Any = None,
    system_name: str | None = None,
) -> tuple[list[str], str, Path | None]:
    """Wrap an argv command with the active sandbox runtime.

    Returns ``(wrapped_argv, backend_name, temp_config_path)``. Caller must
    unlink ``temp_config_path`` (if not None) in a ``finally`` block.
    """
    mode = policy.normalized_mode()
    if mode == "off":
        return list(argv), "none", None
    if os.environ.get(INSIDE) == "1" and which_fn is None:
        return list(argv), "inherited", None
    marked = ["/usr/bin/env", f"{INSIDE}=1", *argv]

    which = which_fn or shutil.which
    sys_name = (system_name or platform.system()).lower()

    srt_bin = which("srt")
    if srt_bin:
        settings = build_srt_settings(policy)
        with tempfile.NamedTemporaryFile(
            prefix="hermes_srt_",
            suffix=".json",
            mode="w",
            encoding="utf-8",
            delete=False,
        ) as tf:
            json.dump(settings, tf, separators=(",", ":"))
            cfg_path = Path(tf.name)
        return [str(srt_bin), "--settings", str(cfg_path), "--", *marked], "srt", cfg_path

    if sys_name == "darwin" and not policy.allow_network_domains:
        seatbelt_bin = which("sandbox-exec")
        if seatbelt_bin:
            profile = build_macos_seatbelt_profile(policy)
            return [str(seatbelt_bin), "-p", profile, *marked], "seatbelt", None

    if mode == "strict":
        raise SandboxUnavailableError(
            "Strict sandbox mode is enabled, but neither 'srt' (@anthropic-ai/sandbox-runtime) "
            "nor macOS 'sandbox-exec' is available on this host."
        )

    return list(argv), "unsandboxed-fallback", None
