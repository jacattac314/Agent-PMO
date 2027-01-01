"""Isolated subprocess runner and agent discovery for Hermes adapters."""

from __future__ import annotations

import shutil
import subprocess
import time
from dataclasses import dataclass
from pathlib import Path
from typing import Any

from hermes.kernel.env import clean_subprocess_env
from hermes.kernel.redaction import bound_text, redact_text
from hermes.kernel.sandbox import (
    CLAUDE_CONFINED,
    CODEX_CONFINED,
    SandboxPolicy,
    SandboxUnavailableError,
    resolve_sandbox_mode,
    wrap_command,
)
from hermes.policy.guardrails import FORBIDDEN_CLI_FLAGS


# `acceptEdits` allows edits inside the copy. Naming Edit or Write here would allow them everywhere.
CLAUDE_ALLOWED_TOOLS = ",".join(
    [
        "Read",
        "Glob",
        "Grep",
        "Bash(python3 *)",
        "Bash(pytest *)",
        "Bash(node *)",
        "Bash(git status*)",
        "Bash(git diff*)",
    ]
)

CLAUDE_DISALLOWED_TOOLS = ",".join(
    [
        "Bash(rm -rf *)",
        "Bash(sudo *)",
        "Bash(osascript *)",
        "Bash(git push *)",
        "Bash(git reset --hard*)",
        "Bash(launchctl *)",
    ]
)


@dataclass(frozen=True)
class AdapterResult:
    agent: str
    ok: bool
    exit_code: int
    stdout: str
    stderr: str
    duration_ms: float
    sandbox_backend: str
    command: list[str]


def detect_available_agents(*, which_fn: Any = None) -> dict[str, str | None]:
    """Report which coding agent CLIs are installed on PATH."""
    which = which_fn or shutil.which
    return {
        "claude": which("claude"),
        "codex": which("codex"),
        "gemini": which("gemini"),
        "ollama": which("ollama"),
    }


def build_agent_argv(agent: str, prompt: str, *, exec_argv: list[str] | None = None) -> list[str]:
    """Build a confined, flag-checked argv for `agent` (or explicit `--exec` argv)."""
    if exec_argv:
        for tok in exec_argv:
            if tok in FORBIDDEN_CLI_FLAGS:
                raise ValueError(f"forbidden CLI flag rejected by policy: {tok}")
        return list(exec_argv)
    name = (agent or "").strip().lower()
    if name == "claude":
        # Nobody is there to answer a permission question, so without these Claude can change nothing.
        return ["claude", "-p", prompt, *CLAUDE_CONFINED, "--permission-mode", "acceptEdits",
                f"--allowedTools={CLAUDE_ALLOWED_TOOLS}", f"--disallowedTools={CLAUDE_DISALLOWED_TOOLS}"]
    if name == "codex":
        return ["codex", "exec", *CODEX_CONFINED, prompt]
    if name == "gemini":
        return ["gemini", "-p", prompt]
    raise ValueError(f"unsupported agent '{agent}'; choose claude, codex, gemini, or pass --exec")


PROVIDER_NETWORK_DOMAINS: dict[str, tuple[str, ...]] = {
    "claude": ("api.anthropic.com",),
    "codex": ("api.openai.com", "chatgpt.com"),
    "gemini": (
        "generativelanguage.googleapis.com",
        "oauth2.googleapis.com",
        "cloudcode-pa.googleapis.com",
        "accounts.google.com",
    ),
}


def _has_native_agent_confinement(agent: str, argv: list[str]) -> bool:
    """Return True when Claude/Codex carries Hermes's built-in tool-confinement flags."""
    norm = (agent or "").strip().lower()
    if norm == "claude":
        return all(tok in argv for tok in CLAUDE_CONFINED)
    if norm == "codex":
        return all(tok in argv for tok in CODEX_CONFINED)
    return False


def run_confined_subprocess(
    argv: list[str],
    *,
    cwd: Path,
    agent: str = "exec",
    timeout: int = 300,
    sandbox_mode: str | None = None,
) -> AdapterResult:
    """Execute an agent argv inside the active OS sandbox with clean_subprocess_env().

    Claude Code and Codex run with their own OS tool sandboxes (`CLAUDE_CONFINED` /
    `CODEX_CONFINED`) so client inference traffic is not air-gapped; Gemini receives an
    explicit provider-domain allowlist; arbitrary `--exec` commands remain air-gapped.
    """
    for tok in argv:
        if tok in FORBIDDEN_CLI_FLAGS:
            raise ValueError(f"forbidden CLI flag rejected by policy: {tok}")
    mode = resolve_sandbox_mode(sandbox_mode)
    norm_agent = (agent or "exec").strip().lower()
    t0 = time.perf_counter()
    cleanup_cfg: Path | None = None
    backend = "none"
    try:
        if mode != "off" and _has_native_agent_confinement(norm_agent, argv):
            wrapped, backend, cleanup_cfg = list(argv), f"native-{norm_agent}", None
        else:
            allow_domains = PROVIDER_NETWORK_DOMAINS.get(norm_agent, ())
            sb_policy = SandboxPolicy(worktree_path=Path(cwd), mode=mode, allow_network_domains=allow_domains)
            wrapped, backend, cleanup_cfg = wrap_command(argv, sb_policy)
        proc = subprocess.run(
            wrapped,
            cwd=str(cwd),
            stdin=subprocess.DEVNULL,
            capture_output=True,
            text=True,
            encoding="utf-8",
            errors="replace",
            timeout=timeout,
            shell=False,
            env=clean_subprocess_env(),
        )
        return AdapterResult(
            agent=agent,
            ok=proc.returncode == 0,
            exit_code=int(proc.returncode),
            stdout=bound_text(redact_text(proc.stdout), 4000),
            stderr=bound_text(redact_text(proc.stderr), 2000),
            duration_ms=round((time.perf_counter() - t0) * 1000.0, 2),
            sandbox_backend=backend,
            command=list(argv),
        )
    except SandboxUnavailableError as exc:
        return AdapterResult(
            agent=agent,
            ok=False,
            exit_code=126,
            stdout="",
            stderr=redact_text(str(exc)),
            duration_ms=round((time.perf_counter() - t0) * 1000.0, 2),
            sandbox_backend="unavailable",
            command=list(argv),
        )
    except subprocess.TimeoutExpired:
        return AdapterResult(
            agent=agent,
            ok=False,
            exit_code=124,
            stdout="",
            stderr=f"agent timed out after {timeout}s",
            duration_ms=round((time.perf_counter() - t0) * 1000.0, 2),
            sandbox_backend=backend,
            command=list(argv),
        )
    finally:
        if cleanup_cfg is not None:
            cleanup_cfg.unlink(missing_ok=True)
