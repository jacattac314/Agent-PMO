"""Scoped non-interactive execution adapters for Claude, Codex, Antigravity (agy) / Gemini, and local Ollama agents."""
from __future__ import annotations

import json
import os
import shutil
import subprocess
import threading
import time
import urllib.error
import urllib.request
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any, Callable

from hermes.sandbox import CLAUDE_CONFINED, CODEX_CONFINED

from .policy import FORBIDDEN_CLI_FLAGS, clean_subprocess_env

CLI_CANDIDATES: dict[str, list[str]] = {
    "claude": [str(Path.home() / ".local" / "bin" / "claude"), "claude"],
    "codex": [
        "/Applications/ChatGPT.app/Contents/Resources/codex-cli/CodexCLI.app/Contents/MacOS/codex",
        "codex",
    ],
    "antigravity": [
        "/opt/homebrew/bin/agy",
        "/usr/local/bin/agy",
        str(Path.home() / ".local" / "bin" / "agy"),
        "agy",
    ],
    "agy": [
        "/opt/homebrew/bin/agy",
        "/usr/local/bin/agy",
        str(Path.home() / ".local" / "bin" / "agy"),
        "agy",
    ],
    "gemini": [
        "/opt/homebrew/bin/agy",
        "/usr/local/bin/agy",
        str(Path.home() / ".local" / "bin" / "gemini"),
        "agy",
        "gemini",
    ],
}

AGY_AGENT_ALIASES = {"antigravity", "agy", "gemini"}
VALID_AGY_MODES = {"accept-edits", "plan", "auto"}
VALID_AGY_EFFORTS = {"none", "low", "medium", "high", "xhigh", "max"}

AUDIT_VERDICT_JSON_SCHEMA = json.dumps(
    {
        "type": "object",
        "required": ["approved", "summary", "defects", "root_cause", "evidence_checked"],
        "additionalProperties": False,
        "properties": {
            "approved": {"type": "boolean"},
            "summary": {"type": "string"},
            "defects": {"type": "array", "items": {"type": "string"}},
            "root_cause": {"type": "string"},
            "evidence_checked": {"type": "array", "items": {"type": "string"}},
        },
    },
    separators=(",", ":"),
)

# `acceptEdits` already allows edits inside the copy. Naming Edit or Write here would allow them everywhere.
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


@dataclass
class AgentRunResult:
    ok: bool
    agent: str
    output: str
    error: str = ""
    duration_ms: int = 0
    conversation_id: str | None = None
    trace_events: list[dict[str, Any]] = field(default_factory=list)


def normalize_agent_family(agent: str) -> str:
    """Map aliases (e.g., agy/antigravity/gemini) to a canonical identity for non-self-review checks."""
    low = (agent or "").strip().lower()
    if low in ("antigravity", "agy", "gemini"):
        return "antigravity"
    return low


def find_cli(agent: str) -> str | None:
    for cand in CLI_CANDIDATES.get((agent or "").strip().lower(), []):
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
    for name in ("claude", "codex", "antigravity", "gemini"):
        path = find_cli(name)
        out[name] = {
            "available": bool(path),
            "backend": "agy-stream-json" if (path and Path(path).name == "agy") else ("cli" if path else "unavailable"),
            "path": path,
        }
    local_model = probe_local_ollama()
    out["local"] = {
        "available": bool(local_model),
        "backend": "ollama-local" if local_model else "unavailable",
        "model": local_model,
    }
    return out


def build_scoped_command(
    agent: str,
    exe: str,
    prompt: str,
    cwd: Path,
    *,
    mode: str | None = None,
    output_format: str | None = None,
    conversation_id: str | None = None,
    effort: str | None = None,
    model: str | None = None,
    json_schema: str | None = None,
    use_shared_server: bool = False,
) -> list[str]:
    """Build a strictly workspace-scoped CLI invocation with forbidden-flag enforcement."""
    resolved_cwd = str(cwd.expanduser().resolve())
    norm = (agent or "").strip().lower()
    if norm == "claude":
        cmd = [
            exe,
            "-p",
            *CLAUDE_CONFINED,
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
    elif norm == "codex":
        cmd = [exe, "exec", *CODEX_CONFINED, prompt]
    elif norm in AGY_AGENT_ALIASES:
        if Path(exe).name == "agy" or norm in ("antigravity", "agy"):
            eff_mode = (mode or "accept-edits").strip().lower()
            if eff_mode not in VALID_AGY_MODES:
                raise ValueError(f"Unsupported agy mode: {eff_mode}")
            eff_fmt = (output_format or ("json" if json_schema else "stream-json")).strip().lower()
            if eff_fmt not in ("text", "json", "stream-json"):
                raise ValueError(f"Unsupported agy output format: {eff_fmt}")
            cmd = [
                exe,
                "--mode",
                eff_mode,
                "--sandbox",
                "--add-dir",
                resolved_cwd,
                "--disable-slash-commands",
                "--output-format",
                eff_fmt,
            ]
            if use_shared_server:
                cmd.append("--server")
            if conversation_id and conversation_id.strip():
                cmd.extend(["--conversation", conversation_id.strip()])
            if effort and effort.strip().lower() in VALID_AGY_EFFORTS:
                cmd.extend(["--effort", effort.strip().lower()])
            if model and model.strip():
                cmd.extend(["--model", model.strip()])
            if json_schema and json_schema.strip():
                cmd.extend(["--json-schema", json_schema.strip()])
            cmd.append(f"-p={prompt}")
        else:
            cmd = [exe, "-p", prompt]
    else:
        raise ValueError(f"Unsupported CLI agent: {agent}")

    for flag in FORBIDDEN_CLI_FLAGS:
        if flag in cmd:
            raise ValueError(f"Refused forbidden CLI flag: {flag}")
    return cmd


def parse_agy_stream_line(line: str) -> dict[str, Any] | None:
    """Parse one NDJSON line from `agy --output-format stream-json` into a normalized event dict."""
    raw = (line or "").strip()
    if not raw:
        return None
    if not raw.startswith("{"):
        return {"kind": "text", "text": raw[:1000]}
    try:
        obj = json.loads(raw)
    except json.JSONDecodeError:
        return {"kind": "text", "text": raw[:1000]}
    if not isinstance(obj, dict):
        return {"kind": "text", "text": str(obj)[:1000]}

    conv_id = (
        obj.get("conversation_id")
        or obj.get("conversationId")
        or obj.get("session_id")
        or obj.get("sessionId")
        or (obj.get("conversation") or {}).get("id")
        if isinstance(obj.get("conversation"), dict)
        else (obj.get("conversation_id") or obj.get("conversationId") or obj.get("session_id") or obj.get("sessionId"))
    )
    ev_type = str(obj.get("type") or obj.get("event") or obj.get("kind") or "event").strip().lower()

    tool_name = (
        obj.get("tool")
        or obj.get("tool_name")
        or obj.get("name")
        or ((obj.get("tool_use") or {}).get("name") if isinstance(obj.get("tool_use"), dict) else None)
    )
    text_val = ""
    for k in ("result", "text", "delta", "content", "message"):
        v = obj.get(k)
        if isinstance(v, str) and v.strip():
            text_val = v
            break
        if isinstance(v, dict):
            nested = v.get("text") or v.get("content")
            if isinstance(nested, str) and nested.strip():
                text_val = nested
                break
        if isinstance(v, list):
            parts = [str(item.get("text") or "") for item in v if isinstance(item, dict) and item.get("text")]
            if parts:
                text_val = "\n".join(parts)
                break

    error_val = ""
    if "error" in ev_type or obj.get("is_error") or obj.get("error"):
        err_raw = obj.get("error")
        if isinstance(err_raw, dict):
            error_val = str(err_raw.get("message") or err_raw)[:600]
        elif err_raw:
            error_val = str(err_raw)[:600]
        elif text_val:
            error_val = text_val[:600]

    event: dict[str, Any] = {"kind": ev_type, "ts": round(time.time(), 3)}
    if conv_id:
        event["conversation_id"] = str(conv_id)
    if tool_name:
        event["tool"] = str(tool_name)
    if text_val:
        event["text"] = text_val[:1200]
    if error_val:
        event["error"] = error_val
    return event


def summarize_agy_stream_events(events: list[dict[str, Any]]) -> tuple[str, str | None, str]:
    """Extract (final_output_text, conversation_id, error_text) from parsed `agy` stream-json events."""
    conv_id: str | None = None
    final_result: str | None = None
    chunks: list[str] = []
    errors: list[str] = []
    for ev in events:
        if ev.get("conversation_id"):
            conv_id = str(ev["conversation_id"])
        if ev.get("error"):
            errors.append(str(ev["error"]))
        kind = str(ev.get("kind") or "")
        txt = str(ev.get("text") or "")
        if not txt:
            continue
        if kind in ("result", "final", "turn_complete", "completed"):
            final_result = txt
        elif kind in ("text", "assistant", "message", "delta", "content_block_delta"):
            chunks.append(txt)
    output = (final_result if final_result is not None else "\n".join(chunks)).strip()
    return output, conv_id, "; ".join(errors)[:600]


def invoke_cli_agent(
    agent: str,
    prompt: str,
    cwd: Path,
    *,
    timeout: int = 180,
    on_heartbeat: Callable[[int | None], None] | None = None,
    on_event: Callable[[dict[str, Any]], None] | None = None,
    conversation_id: str | None = None,
    effort: str | None = None,
    model: str | None = None,
    mode: str | None = None,
    use_shared_server: bool = False,
    exe_override: str | None = None,
) -> AgentRunResult:
    started = time.monotonic()
    norm = (agent or "").strip().lower()
    if norm == "local":
        model_name = model or probe_local_ollama()
        if not model_name:
            return AgentRunResult(ok=False, agent=agent, output="", error="Local Ollama service unavailable")
        base = os.environ.get("OLLAMA_HOST", "http://127.0.0.1:11434").rstrip("/")
        payload = json.dumps({"model": model_name, "messages": [{"role": "user", "content": prompt}]}).encode("utf-8")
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
                return AgentRunResult(
                    ok=bool(txt.strip()),
                    agent=agent,
                    output=txt.strip(),
                    duration_ms=int((time.monotonic() - started) * 1000),
                )
        except Exception as exc:  # noqa: BLE001
            return AgentRunResult(
                ok=False,
                agent=agent,
                output="",
                error=str(exc),
                duration_ms=int((time.monotonic() - started) * 1000),
            )

    if norm in AGY_AGENT_ALIASES and mode != "plan":
        return AgentRunResult(
            ok=False,
            agent=agent,
            output="",
            error=f"{agent} can plan and review but not edit: nothing here proves that it stays in its copy. Use claude or codex.",
        )
    exe = exe_override or find_cli(norm)
    if not exe:
        return AgentRunResult(ok=False, agent=agent, output="", error=f"{agent} CLI not found")

    is_agy_stream = norm in AGY_AGENT_ALIASES and (Path(exe).name == "agy" or norm in ("antigravity", "agy"))
    cmd = build_scoped_command(
        norm,
        exe,
        prompt,
        cwd,
        mode=mode,
        output_format="stream-json" if is_agy_stream else None,
        conversation_id=conversation_id,
        effort=effort,
        model=model,
        use_shared_server=use_shared_server,
    )
    proc = subprocess.Popen(
        cmd,
        cwd=str(cwd),
        env=clean_subprocess_env(),
        stdin=subprocess.DEVNULL,  # Codex waits for piped input to end before it starts
        stdout=subprocess.PIPE,
        stderr=subprocess.PIPE,
        text=True,
        bufsize=1,
    )
    if on_heartbeat:
        on_heartbeat(proc.pid)

    stdout_lines: list[str] = []
    stderr_lines: list[str] = []
    trace_events: list[dict[str, Any]] = []

    def _read_stdout() -> None:
        if not proc.stdout:
            return
        for raw_line in proc.stdout:
            stdout_lines.append(raw_line)
            if is_agy_stream:
                ev = parse_agy_stream_line(raw_line)
                if ev:
                    if len(trace_events) < 120:
                        trace_events.append(ev)
                    if on_heartbeat:
                        on_heartbeat(proc.pid)
                    if on_event:
                        on_event(ev)

    def _read_stderr() -> None:
        if not proc.stderr:
            return
        for raw_line in proc.stderr:
            stderr_lines.append(raw_line)

    t_out = threading.Thread(target=_read_stdout, daemon=True)
    t_err = threading.Thread(target=_read_stderr, daemon=True)
    t_out.start()
    t_err.start()

    try:
        deadline = time.monotonic() + float(timeout)
        while proc.poll() is None:
            if time.monotonic() >= deadline:
                proc.kill()
                proc.wait(timeout=2)
                t_out.join(timeout=1)
                t_err.join(timeout=1)
                return AgentRunResult(
                    ok=False,
                    agent=agent,
                    output="".join(stdout_lines).strip(),
                    error=f"{agent} timed out after {timeout}s",
                    duration_ms=int((time.monotonic() - started) * 1000),
                    trace_events=trace_events,
                )
            if on_heartbeat:
                on_heartbeat(proc.pid)
            try:
                proc.wait(timeout=0.5)
            except subprocess.TimeoutExpired:
                continue

        t_out.join(timeout=2)
        t_err.join(timeout=2)
    finally:
        if proc.stdout:
            proc.stdout.close()
        if proc.stderr:
            proc.stderr.close()
    dur = int((time.monotonic() - started) * 1000)
    err_str = "".join(stderr_lines).strip()

    if is_agy_stream:
        out_str, parsed_conv_id, stream_err = summarize_agy_stream_events(trace_events)
        if not out_str:
            out_str = "".join(stdout_lines).strip()
        if proc.returncode != 0 or stream_err:
            return AgentRunResult(
                ok=False,
                agent=agent,
                output=out_str,
                error=(stream_err or err_str or out_str or f"exit {proc.returncode}")[:600],
                duration_ms=dur,
                conversation_id=parsed_conv_id or conversation_id,
                trace_events=trace_events,
            )
        return AgentRunResult(
            ok=True,
            agent=agent,
            output=out_str,
            duration_ms=dur,
            conversation_id=parsed_conv_id or conversation_id,
            trace_events=trace_events,
        )

    out_str = "".join(stdout_lines).strip()
    if proc.returncode != 0:
        return AgentRunResult(
            ok=False,
            agent=agent,
            output=out_str,
            error=(err_str or out_str or f"exit {proc.returncode}")[:600],
            duration_ms=dur,
        )
    return AgentRunResult(ok=True, agent=agent, output=out_str, duration_ms=dur)


def parse_agy_audit_payload(raw_output: str) -> dict[str, Any]:
    """Validate and unpack strict JSON audit output from `agy --mode plan --json-schema --output-format json`."""
    text = (raw_output or "").strip()
    if not text:
        raise ValueError("Empty audit output")
    data = json.loads(text)
    if isinstance(data, dict) and "approved" not in data:
        # Handle envelope format {"result": "{...}"} or {"result": {...}}
        for key in ("result", "output", "response", "structured_output"):
            inner = data.get(key)
            if isinstance(inner, dict) and "approved" in inner:
                data = inner
                break
            if isinstance(inner, str) and inner.strip().startswith("{"):
                parsed_inner = json.loads(inner)
                if isinstance(parsed_inner, dict) and "approved" in parsed_inner:
                    data = parsed_inner
                    break
    if not isinstance(data, dict) or not isinstance(data.get("approved"), bool):
        raise ValueError("Audit payload missing required boolean 'approved' field")
    defects = data.get("defects") if isinstance(data.get("defects"), list) else []
    evidence = data.get("evidence_checked") if isinstance(data.get("evidence_checked"), list) else []
    return {
        "approved": bool(data["approved"]),
        "summary": str(data.get("summary") or "").strip(),
        "defects": [str(d).strip() for d in defects if str(d).strip()],
        "root_cause": str(data.get("root_cause") or "").strip(),
        "evidence_checked": [str(e).strip() for e in evidence if str(e).strip()],
    }


def run_agy_independent_audit(
    *,
    worktree_dir: Path,
    worker_agent: str,
    reviewer_agent: str,
    changed_files: list[str],
    diff_stat: str,
    test_summary: str,
    test_passed: bool,
    test_count: int,
    commit_sha: str | None,
    timeout: int = 120,
    effort: str = "high",
    use_shared_server: bool = False,
    exe_override: str | None = None,
    runner: Callable[[list[str], Path, int], tuple[int, str, str]] | None = None,
) -> dict[str, Any]:
    """Run Antigravity (`agy`) in strict read-only `--mode plan --json-schema` to independently audit worktree evidence."""
    if normalize_agent_family(worker_agent) == normalize_agent_family(reviewer_agent):
        return {
            "reviewer": reviewer_agent,
            "approved": False,
            "notes": "Self-review rejected: Antigravity cannot independently audit its own implementation.",
            "fabricated_rejected": True,
            "defects": ["self-review"],
            "command": [],
        }
    if not changed_files or not test_passed or test_count <= 0 or not commit_sha:
        return {
            "reviewer": reviewer_agent,
            "approved": False,
            "notes": "Audit skipped/rejected: prerequisite diff, passing tests, or verified commit missing.",
            "fabricated_rejected": False,
            "defects": ["missing prerequisite evidence"],
            "command": [],
        }

    # An injected runner (tests, a remote worker) runs the command itself, so the local binary is optional.
    exe = exe_override or find_cli("antigravity") or ("agy" if runner is not None else None)
    if not exe:
        return {
            "reviewer": reviewer_agent,
            "approved": False,
            "notes": "Antigravity CLI (`agy`) unavailable for independent audit.",
            "fabricated_rejected": False,
            "defects": ["agy unavailable"],
            "command": [],
        }

    audit_prompt = (
        "Perform a strict read-only independent engineering audit of this isolated worktree commit. "
        "Do not edit files or run destructive commands.\n"
        f"Worker agent: @{worker_agent}\n"
        f"Commit SHA: {commit_sha}\n"
        f"Changed files: {', '.join(changed_files)}\n"
        f"Diff stat:\n{diff_stat}\n"
        f"Executed tests: {test_summary} ({test_count} tests)\n"
        "Inspect the commit diff and tests. Approve ONLY if real functional changes satisfy the task and tests are genuine."
    )
    cmd = build_scoped_command(
        "antigravity",
        exe,
        audit_prompt,
        worktree_dir,
        mode="plan",
        output_format="json",
        effort=effort,
        json_schema=AUDIT_VERDICT_JSON_SCHEMA,
        use_shared_server=use_shared_server,
    )

    if runner is not None:
        rc, out, err = runner(cmd, worktree_dir, timeout)
    else:
        try:
            proc = subprocess.run(
                cmd,
                cwd=str(worktree_dir),
                env=clean_subprocess_env(),
                stdin=subprocess.DEVNULL,
                capture_output=True,
                text=True,
                timeout=timeout,
            )
            rc, out, err = proc.returncode, proc.stdout or "", proc.stderr or ""
        except subprocess.TimeoutExpired:
            return {
                "reviewer": reviewer_agent,
                "approved": False,
                "notes": f"Antigravity audit timed out after {timeout}s.",
                "fabricated_rejected": False,
                "defects": ["audit timeout"],
                "command": cmd,
            }
        except OSError as exc:
            return {
                "reviewer": reviewer_agent,
                "approved": False,
                "notes": f"Antigravity audit launch failed: {exc}",
                "fabricated_rejected": False,
                "defects": [str(exc)],
                "command": cmd,
            }

    if rc != 0:
        return {
            "reviewer": reviewer_agent,
            "approved": False,
            "notes": f"Antigravity audit failed (exit {rc}): {(err or out).strip()[:400]}",
            "fabricated_rejected": False,
            "defects": [f"audit exit {rc}"],
            "command": cmd,
        }

    try:
        verdict = parse_agy_audit_payload(out)
    except (json.JSONDecodeError, ValueError) as exc:
        return {
            "reviewer": reviewer_agent,
            "approved": False,
            "notes": f"Antigravity audit returned invalid JSON schema payload (fail-closed): {exc}",
            "fabricated_rejected": False,
            "defects": ["invalid audit json"],
            "command": cmd,
        }

    notes = verdict["summary"] or ("Approved by Antigravity read-only audit." if verdict["approved"] else "Rejected by Antigravity audit.")
    if verdict["defects"]:
        notes = f"{notes} Defects: {'; '.join(verdict['defects'])}"
    if not verdict["approved"] and verdict["root_cause"]:
        notes = f"{notes} Root cause: {verdict['root_cause']}"
    return {
        "reviewer": reviewer_agent,
        "approved": verdict["approved"],
        "notes": notes[:1000],
        "fabricated_rejected": False,
        "defects": verdict["defects"],
        "evidence_checked": verdict["evidence_checked"],
        "command": cmd,
    }
