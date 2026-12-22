"""Scoped non-interactive execution adapters for Claude, Codex, Gemini (agy), and local Ollama CLI agents."""
from __future__ import annotations

import json
import os
import shutil
import subprocess
import time
import urllib.error
import urllib.request
from dataclasses import dataclass
from pathlib import Path
from typing import Callable

from .policy import FORBIDDEN_CLI_FLAGS, clean_subprocess_env

CLI_CANDIDATES: dict[str, list[str]] = {
    "claude": [str(Path.home() / ".local" / "bin" / "claude"), "claude"],
    "codex": [
        "/Applications/ChatGPT.app/Contents/Resources/codex-cli/CodexCLI.app/Contents/MacOS/codex",
        "codex",
    ],
    "gemini": [
        "/opt/homebrew/bin/agy",
        "/usr/local/bin/agy",
        str(Path.home() / ".local" / "bin" / "gemini"),
        "agy",
        "gemini",
    ],
}

CLAUDE_ALLOWED_TOOLS = ",".join(
    [
        "Read",
        "Edit",
        "Write",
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


@dataclass
class AgentRunResult:
    ok: bool
    agent: str
    output: str
    error: str = ""
    duration_ms: int = 0


def find_cli(agent: str) -> str | None:
    for cand in CLI_CANDIDATES.get(agent, []):
        if os.path.isabs(cand):
            if os.path.isfile(cand) and os.access(cand, os.X_OK):
                return cand
        else:
            found = shutil.which(cand)
            if found:
                return found
    return None


def probe_local_ollama() -> str | None:
    if os.environ.get("HERMES_DISABLE_LOCAL_PROBE") == "1":
        return None
    base = os.environ.get("OLLAMA_HOST", "http://127.0.0.1:11434").rstrip("/")
    try:
        with urllib.request.urlopen(f"{base}/api/tags", timeout=1.0) as resp:
            if resp.status == 200:
                data = json.loads(resp.read().decode("utf-8", errors="ignore"))
                models = data.get("models") or []
                if models and models[0].get("name"):
                    return str(models[0]["name"])
    except Exception:  # noqa: BLE001
        return None
    return None


def discover_available_agents() -> dict[str, dict[str, object]]:
    out: dict[str, dict[str, object]] = {}
    for name in ("claude", "codex", "gemini"):
        path = find_cli(name)
        out[name] = {"available": bool(path), "backend": "cli" if path else "unavailable", "path": path}
    local_model = probe_local_ollama()
    out["local"] = {
        "available": bool(local_model),
        "backend": "ollama-local" if local_model else "unavailable",
        "model": local_model,
    }
    return out


def build_scoped_command(agent: str, exe: str, prompt: str, cwd: Path) -> list[str]:
    resolved_cwd = str(cwd.expanduser().resolve())
    if agent == "claude":
        cmd = [
            exe,
            "-p",
            "--permission-mode",
            "acceptEdits",
            "--add-dir",
            resolved_cwd,
            "--allowedTools",
            CLAUDE_ALLOWED_TOOLS,
            "--disallowedTools",
            CLAUDE_DISALLOWED_TOOLS,
            "--",
            prompt,
        ]
    elif agent == "codex":
        cmd = [exe, "exec", "--sandbox", "workspace-write", "--approve-for-me", prompt]
    elif agent == "gemini":
        if Path(exe).name == "agy":
            cmd = [
                exe,
                "--mode",
                "accept-edits",
                "--sandbox",
                "--add-dir",
                resolved_cwd,
                "--disable-slash-commands",
                "--output-format",
                "text",
                f"-p={prompt}",
            ]
        else:
            cmd = [exe, "-p", prompt]
    else:
        raise ValueError(f"Unsupported CLI agent: {agent}")

    for flag in FORBIDDEN_CLI_FLAGS:
        if flag in cmd:
            raise ValueError(f"Refused forbidden CLI flag: {flag}")
    return cmd


def invoke_cli_agent(
    agent: str,
    prompt: str,
    cwd: Path,
    *,
    timeout: int = 180,
    on_heartbeat: Callable[[int | None], None] | None = None,
) -> AgentRunResult:
    started = time.monotonic()
    if agent == "local":
        model = probe_local_ollama()
        if not model:
            return AgentRunResult(ok=False, agent=agent, output="", error="Local Ollama service unavailable")
        base = os.environ.get("OLLAMA_HOST", "http://127.0.0.1:11434").rstrip("/")
        payload = json.dumps({"model": model, "messages": [{"role": "user", "content": prompt}]}).encode("utf-8")
        req = urllib.request.Request(
            f"{base}/v1/chat/completions",
            data=payload,
            headers={"Content-Type": "application/json"},
            method="POST",
        )
        try:
            with urllib.request.urlopen(req, timeout=timeout) as resp:
                data = json.loads(resp.read().decode("utf-8", errors="ignore"))
                txt = ((data.get("choices") or [{}])[0].get("message") or {}).get("content") or ""
                return AgentRunResult(ok=bool(txt.strip()), agent=agent, output=txt.strip(), duration_ms=int((time.monotonic() - started) * 1000))
        except Exception as exc:  # noqa: BLE001
            return AgentRunResult(ok=False, agent=agent, output="", error=str(exc), duration_ms=int((time.monotonic() - started) * 1000))

    exe = find_cli(agent)
    if not exe:
        return AgentRunResult(ok=False, agent=agent, output="", error=f"{agent} CLI not found")

    cmd = build_scoped_command(agent, exe, prompt, cwd)
    proc = subprocess.Popen(
        cmd,
        cwd=str(cwd),
        env=clean_subprocess_env(),
        stdout=subprocess.PIPE,
        stderr=subprocess.PIPE,
        text=True,
    )
    if on_heartbeat:
        on_heartbeat(proc.pid)

    deadline = time.monotonic() + float(timeout)
    while proc.poll() is None:
        if time.monotonic() >= deadline:
            proc.kill()
            proc.wait(timeout=2)
            return AgentRunResult(
                ok=False,
                agent=agent,
                output="",
                error=f"{agent} timed out after {timeout}s",
                duration_ms=int((time.monotonic() - started) * 1000),
            )
        if on_heartbeat:
            on_heartbeat(proc.pid)
        try:
            proc.wait(timeout=0.5)
        except subprocess.TimeoutExpired:
            continue

    out = (proc.stdout.read() if proc.stdout else "").strip()
    err = (proc.stderr.read() if proc.stderr else "").strip()
    dur = int((time.monotonic() - started) * 1000)
    if proc.returncode != 0:
        return AgentRunResult(ok=False, agent=agent, output=out, error=(err or out or f"exit {proc.returncode}")[:600], duration_ms=dur)
    return AgentRunResult(ok=True, agent=agent, output=out, duration_ms=dur)
