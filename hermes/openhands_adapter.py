"""Opt-in, policy-gated OpenHands Software Agent SDK provider adapter.

Preserves Hermes's zero-dependency core (`dependencies = []`), ADR 0002 ($0 local-first /
subscription-first boundary via `clean_env()`), ADR 0004 (deterministic policy outside the
model), and Python >=3.10 compatibility (`openhands-sdk==1.73.1` requires Python >=3.12).

Never enables unrestricted (`--allow yolo`) execution or bypasses Hermes approvals.
`live_verified` remains False until authenticated execution is verified on target hardware.
"""

from __future__ import annotations

import importlib.util
import json
import re
import shutil
import subprocess
import threading
import time
import urllib.parse
import uuid
from pathlib import Path
from typing import Any, Callable

from hermes.policy import (
    Decision,
    PolicyEngine,
    PolicyRequest,
    is_agent_actor,
    validate_project_path,
)
from hermes.providers import (
    AgentProvider,
    ProviderCapabilities,
    ProviderResult,
    SubprocessRunner,
    _validate_local_endpoint,
    clean_env,
    detect_quota_exhaustion,
)
from hermes.redaction import bound_text, redact_structure, redact_text

PLAN_TOOL_ALLOWLIST: tuple[str, ...] = ("file_read", "grep", "glob")
EXECUTE_TOOL_ALLOWLIST: tuple[str, ...] = ("file_read", "file_edit", "grep", "glob", "terminal_sandboxed")
ALLOWED_EXTRA_FLAGS = frozenset({"--max-iterations", "--read-only"})
_METERED_MODEL_PREFIXES = (
    "gpt-",
    "openai/",
    "o1",
    "o3",
    "o4",
    "claude-",
    "anthropic/",
    "gemini/",
    "google/",
    "vertex_ai/",
    "bedrock/",
    "azure/",
    "xai/",
)
_SHELL_META_RE = re.compile(r"[;&|`$<>()\n\r\x00]")

SDKRunner = Callable[[dict[str, Any], dict[str, str], str, int, threading.Event], tuple[int, str, str]]


def _is_sdk_installed() -> bool:
    try:
        return importlib.util.find_spec("openhands.sdk") is not None
    except (ImportError, ValueError):
        return False


def _is_linked_git_worktree(cwd: str) -> bool:
    """Return True only when cwd is a linked git worktree (not a plain folder or primary checkout)."""
    path = Path(cwd)
    if not path.is_dir():
        return False
    dot_git = path / ".git"
    if not dot_git.is_file():
        return False
    try:
        proc = subprocess.run(
            ["git", "-C", str(path), "rev-parse", "--git-dir", "--git-common-dir"],
            capture_output=True,
            text=True,
            timeout=5,
        )
        if proc.returncode != 0:
            return False
        lines = [ln.strip() for ln in proc.stdout.splitlines() if ln.strip()]
        if len(lines) < 2:
            return False
        git_dir = (path / lines[0]).resolve()
        common_dir = (path / lines[1]).resolve()
        return git_dir != common_dir and "worktrees" in git_dir.parts
    except Exception:
        return False


def _redact_url_userinfo(url: str) -> str:
    parsed = urllib.parse.urlparse(url)
    if parsed.username or parsed.password:
        host = parsed.hostname or ""
        if parsed.port:
            host = f"{host}:{parsed.port}"
        return urllib.parse.urlunparse(parsed._replace(netloc=f"[REDACTED]@{host}"))
    return url


def _validate_model_cost_boundary(model: str, base_url: str, *, allow_metered_api: bool) -> tuple[str, str]:
    cleaned_model = (model or "").strip()
    if not cleaned_model:
        raise ValueError("OpenHandsAdapter requires a non-empty model identifier")
    cleaned_url = _validate_local_endpoint(base_url, allow_non_loopback=allow_metered_api)
    if not allow_metered_api:
        low_model = cleaned_model.lower()
        if any(low_model.startswith(prefix) for prefix in _METERED_MODEL_PREFIXES):
            raise ValueError(
                f"Metered model '{cleaned_model}' rejected under $0 local-first policy; "
                "use a loopback local model (e.g. ollama/qwen3:30b) or explicitly opt in"
            )
        if not (low_model.startswith("ollama/") or low_model.startswith("local/") or low_model.startswith("lmstudio/")):
            raise ValueError(
                f"Model '{cleaned_model}' is not an explicitly local provider prefix "
                "(expected ollama/, local/, or lmstudio/)"
            )
    return cleaned_model, cleaned_url


def _validate_identifier(project: str, extra_flags: dict[str, str | None] | None) -> None:
    if (
        not project
        or project in (".", "..")
        or project.startswith("-")
        or _SHELL_META_RE.search(project)
        or ".." in project
        or "/" in project
        or "\\" in project
    ):
        raise ValueError("Unsafe project identifier rejected")
    for flag, val in (extra_flags or {}).items():
        if flag not in ALLOWED_EXTRA_FLAGS:
            raise ValueError(f"Flag '{flag}' is not in OpenHands adapter allowlist")
        if val is not None and _SHELL_META_RE.search(str(val)):
            raise ValueError(f"Shell metacharacters rejected in value for '{flag}'")
        if flag == "--max-iterations":
            if val is None:
                raise ValueError("--max-iterations requires an integer value")
            parsed = int(str(val))
            if parsed < 1:
                raise ValueError("--max-iterations must be >= 1")


class OpenHandsAdapter(AgentProvider):
    """Fail-closed AgentProvider backed by OpenHands Software Agent SDK (opt-in)."""

    name = "openhands"

    def __init__(
        self,
        *,
        model: str = "ollama/qwen3:30b",
        base_url: str = "http://127.0.0.1:11434",
        allow_metered_api: bool = False,
        max_iterations: int = 8,
        policy_engine: PolicyEngine | None = None,
        device_id: str = "mac-studio",
        sdk_runner: SDKRunner | None = None,
        subprocess_runner: SubprocessRunner | None = None,
        live_enabled: bool = False,
        max_output_chars: int = 4000,
    ) -> None:
        self.model, self.base_url = _validate_model_cost_boundary(
            model, base_url, allow_metered_api=allow_metered_api
        )
        self.allow_metered_api = bool(allow_metered_api)
        self.max_iterations = max(1, min(int(max_iterations), 30))
        self.policy_engine = policy_engine
        self.device_id = device_id
        self.sdk_runner = sdk_runner
        self.subprocess_runner = subprocess_runner
        self.live_enabled = bool(live_enabled)
        self.max_output_chars = max_output_chars
        self._active_cancels: dict[str, threading.Event] = {}
        self._lock = threading.Lock()

    def capabilities(self) -> ProviderCapabilities:
        return ProviderCapabilities(
            name=self.name,
            supports_plan=True,
            supports_execute=True,
            supports_cancel=True,
            local_only=not self.allow_metered_api,
            subscription_cli=False,
            live_verified=False,
        )

    def health(self) -> dict[str, Any]:
        sdk_installed = _is_sdk_installed()
        cli_found = bool(shutil.which("openhands"))
        return {
            "agent": self.name,
            "sdk_installed": sdk_installed,
            "cli_found": cli_found,
            "model": self.model,
            "base_url": _redact_url_userinfo(self.base_url),
            "live_enabled": self.live_enabled,
            "live_bridge_ready": False,
            "live_verified": False,
            "available": (self.sdk_runner is not None) or (self.subprocess_runner is not None),
        }

    def cancel(self, run_id: str) -> bool:
        with self._lock:
            ev = self._active_cancels.get(run_id)
            if ev is not None:
                ev.set()
                return True
        return False

    def _check_permission(
        self,
        *,
        mode: str,
        project: str,
        cwd: str,
        isolated_worktree: bool,
        approval_granted: bool,
        approval_actor: str,
    ) -> tuple[bool, str]:
        if self.policy_engine is None:
            return False, "PolicyEngine is required for OpenHands execution (fail-closed)"

        if not self.policy_engine.allowed_roots:
            return False, "sandbox root violation: no allowed project roots configured"

        ok_path, _, path_reason = validate_project_path(cwd, self.policy_engine.allowed_roots)
        if not ok_path:
            return False, f"sandbox root violation: {path_reason}"

        if mode == "execute" and isolated_worktree and not _is_linked_git_worktree(cwd):
            return False, "isolated_worktree=True rejected: cwd is not a linked git worktree"

        if mode == "execute" and not isolated_worktree:
            actor = (approval_actor or "").strip()
            if not approval_granted:
                return False, "operator approval required for non-isolated OpenHands execution"
            if not actor or is_agent_actor(actor):
                return False, "model/agent actor cannot authorize OpenHands execution"

        if mode == "plan":
            action = "chat_read"
        elif isolated_worktree:
            action = "isolated_delivery"
        else:
            action = "chat_execute"

        req_actor = (approval_actor or "").strip() or ("plan-reader" if mode == "plan" else "unverified")
        decision = self.policy_engine.evaluate(
            PolicyRequest(
                action=action,
                project=project,
                device=self.device_id,
                project_path=cwd,
                actor=req_actor,
                metadata={"isolated_worktree": isolated_worktree, "provider": self.name},
            )
        )
        if decision.decision == Decision.DENY:
            return False, f"policy denied: {decision.reason}"
        if decision.decision == Decision.REQUIRE_APPROVAL:
            actor = (approval_actor or "").strip()
            if not approval_granted or not actor or is_agent_actor(actor):
                return False, f"operator approval required: {decision.reason}"
        return True, "ok"

    def _build_request(
        self,
        *,
        mode: str,
        project: str,
        cwd: str,
        prompt: str,
        isolated_worktree: bool,
        extra_flags: dict[str, str | None] | None,
    ) -> dict[str, Any]:
        effective_read_only = mode == "plan" or ("--read-only" in (extra_flags or {}))
        allowed_tools = PLAN_TOOL_ALLOWLIST if effective_read_only else EXECUTE_TOOL_ALLOWLIST
        max_iters = self.max_iterations
        if extra_flags and extra_flags.get("--max-iterations") is not None:
            parsed_iters = int(str(extra_flags["--max-iterations"]))
            max_iters = max(1, min(parsed_iters, self.max_iterations))
        return {
            "provider": self.name,
            "mode": "plan" if effective_read_only else mode,
            "project": project,
            "workspace_cwd": cwd,
            "isolated_worktree": bool(isolated_worktree),
            "read_only": effective_read_only,
            "allowed_tools": list(allowed_tools),
            "model": self.model,
            "base_url": self.base_url,
            "max_iterations": max_iters,
            "yolo": False,
            "prompt": prompt,
        }

    def _default_live_sdk_runner(
        self,
        request: dict[str, Any],
        env: dict[str, str],
        cwd: str,
        timeout: int,
        cancel_ev: threading.Event,
    ) -> tuple[int, str, str]:
        """Minimal optional bridge to OpenHands SDK v1.73.1 when installed and live_enabled=True."""
        if not _is_sdk_installed():
            return 126, "", "openhands-sdk is not installed (install optional extra 'hermes-pmo[openhands]' on Python >=3.12)"
        if cancel_ev.is_set():
            return 130, "", "cancelled"
        # Do not invoke unrestricted LocalConversation defaults without an explicit audited tool wrapper.
        return 126, "", "live OpenHands LocalConversation execution requires explicit audited tool binding and hardware verification"

    def _invoke(
        self,
        prompt: str,
        *,
        mode: str,
        project: str,
        cwd: str,
        timeout: int,
        context: str,
        isolated_worktree: bool = False,
        approval_granted: bool = False,
        approval_actor: str = "",
        extra_flags: dict[str, str | None] | None = None,
        cancel_event: threading.Event | None = None,
    ) -> ProviderResult:
        run_id = f"oh-{uuid.uuid4().hex[:10]}"
        t0 = time.perf_counter()

        try:
            _validate_identifier(project, extra_flags)
            if "\x00" in prompt or "\x00" in context:
                raise ValueError("Null byte in prompt or context rejected")
        except ValueError as exc:
            return ProviderResult(
                agent=self.name,
                ok=False,
                exit_code=2,
                output="",
                error=str(exc),
                duration_ms=round((time.perf_counter() - t0) * 1000.0, 3),
                run_id=run_id,
                evidence={"allowlist_rejected": True, "live_verified": False},
            )

        if self.sdk_runner is None and self.subprocess_runner is None and not self.live_enabled:
            return ProviderResult(
                agent=self.name,
                ok=False,
                exit_code=126,
                output="",
                error="OpenHands live execution disabled until SDK installation and hardware verification gates pass",
                duration_ms=round((time.perf_counter() - t0) * 1000.0, 3),
                run_id=run_id,
                evidence={"live_verified": False, "sdk_installed": _is_sdk_installed()},
            )

        permitted, perm_reason = self._check_permission(
            mode=mode,
            project=project,
            cwd=cwd,
            isolated_worktree=isolated_worktree,
            approval_granted=approval_granted,
            approval_actor=approval_actor,
        )
        if not permitted:
            return ProviderResult(
                agent=self.name,
                ok=False,
                exit_code=126,
                output="",
                error=perm_reason,
                duration_ms=round((time.perf_counter() - t0) * 1000.0, 3),
                run_id=run_id,
                evidence={"policy_blocked": True, "live_verified": False},
            )

        ev = cancel_event or threading.Event()
        if ev.is_set():
            return ProviderResult(
                agent=self.name,
                ok=False,
                exit_code=130,
                output="",
                error="cancelled",
                cancelled=True,
                duration_ms=round((time.perf_counter() - t0) * 1000.0, 3),
                run_id=run_id,
                evidence={"cancelled": True, "live_verified": False},
            )

        full_prompt = f"{context}\n\n{prompt}".strip() if context else prompt
        request = self._build_request(
            mode=mode,
            project=project,
            cwd=cwd,
            prompt=full_prompt,
            isolated_worktree=isolated_worktree,
            extra_flags=extra_flags,
        )
        env = clean_env()

        with self._lock:
            self._active_cancels[run_id] = ev
        try:
            if self.sdk_runner is not None:
                code, stdout, stderr = self.sdk_runner(request, env, cwd, timeout, ev)
            elif self.subprocess_runner is not None:
                argv = [
                    "openhands",
                    "--headless",
                    "--mode",
                    str(request["mode"]),
                    "--project",
                    project,
                    "--model",
                    str(request["model"]),
                    "--base-url",
                    str(request["base_url"]),
                    "--allowed-tools",
                    ",".join(request["allowed_tools"]),
                    "--max-iterations",
                    str(request["max_iterations"]),
                ]
                if request["read_only"]:
                    argv.append("--read-only")
                argv.extend(["--", full_prompt])
                code, stdout, stderr = self.subprocess_runner(argv, env, cwd, timeout, ev)
            else:
                code, stdout, stderr = self._default_live_sdk_runner(request, env, cwd, timeout, ev)
        except Exception as exc:
            return ProviderResult(
                agent=self.name,
                ok=False,
                exit_code=1,
                output="",
                error=redact_text(f"runner exception: {type(exc).__name__}"),
                duration_ms=round((time.perf_counter() - t0) * 1000.0, 3),
                run_id=run_id,
                evidence={"live_verified": False},
            )
        finally:
            with self._lock:
                self._active_cancels.pop(run_id, None)

        duration_ms = round((time.perf_counter() - t0) * 1000.0, 3)
        combined = f"{stdout}\n{stderr}"
        redacted_out = bound_text(redact_text(stdout.strip()), self.max_output_chars)
        exhausted = (code != 0 or not redacted_out) and detect_quota_exhaustion(combined)
        cancelled = code == 130 or ev.is_set()

        if cancelled:
            return ProviderResult(
                agent=self.name,
                ok=False,
                exit_code=130,
                output="",
                error="cancelled",
                cancelled=True,
                duration_ms=duration_ms,
                run_id=run_id,
                evidence={"cancelled": True, "live_verified": False},
            )
        if code == 124:
            return ProviderResult(
                agent=self.name,
                ok=False,
                exit_code=124,
                output="",
                error=f"timed out after {timeout}s",
                duration_ms=duration_ms,
                run_id=run_id,
                evidence={"timed_out": True, "live_verified": False},
            )
        if exhausted:
            return ProviderResult(
                agent=self.name,
                ok=False,
                exit_code=code or 429,
                output="",
                error=bound_text(redact_text(stderr or stdout), 500) or "quota exhausted",
                quota_exhausted=True,
                duration_ms=duration_ms,
                run_id=run_id,
                evidence={"quota_exhausted": True, "live_verified": False},
            )
        if code != 0:
            return ProviderResult(
                agent=self.name,
                ok=False,
                exit_code=code,
                output=redacted_out,
                error=bound_text(redact_text(stderr.strip()), 1000) or f"exit code {code}",
                duration_ms=duration_ms,
                run_id=run_id,
                evidence={"exit_code": code, "live_verified": False},
            )

        try:
            parsed = json.loads(stdout)
            if not isinstance(parsed, dict) or not isinstance(parsed.get("summary"), str) or not parsed["summary"].strip():
                raise ValueError("missing non-empty 'summary' string in JSON response")
        except Exception as exc:
            return ProviderResult(
                agent=self.name,
                ok=False,
                exit_code=65,
                output="",
                error=bound_text(redact_text(f"malformed OpenHands output: {exc}"), 1000),
                duration_ms=duration_ms,
                run_id=run_id,
                evidence={"malformed_output": True, "live_verified": False},
            )

        files_changed = parsed.get("files_changed", [])
        tool_invocations = parsed.get("tool_invocations", [])
        redacted_summary = bound_text(redact_text(parsed["summary"].strip()), self.max_output_chars)
        return ProviderResult(
            agent=self.name,
            ok=True,
            exit_code=0,
            output=redacted_summary,
            duration_ms=duration_ms,
            run_id=run_id,
            evidence={
                "exit_code": 0,
                "mode": request["mode"],
                "model": self.model,
                "allowed_tools": list(request["allowed_tools"]),
                "yolo": False,
                "files_changed": [redact_text(str(f)) for f in files_changed] if isinstance(files_changed, list) else [],
                "tool_invocations": redact_structure(
                    tool_invocations if isinstance(tool_invocations, list) else [],
                    strip_sensitive_keys=True,
                    max_str_chars=500,
                ),
                "live_verified": False,
                "shell": False,
            },
        )

    def plan(
        self,
        prompt: str,
        *,
        project: str,
        cwd: str = ".",
        timeout: int = 60,
        context: str = "",
        extra_flags: dict[str, str | None] | None = None,
    ) -> ProviderResult:
        return self._invoke(
            prompt,
            mode="plan",
            project=project,
            cwd=cwd,
            timeout=timeout,
            context=context,
            extra_flags=extra_flags,
            isolated_worktree=False,
            approval_granted=False,
        )

    def execute(
        self,
        prompt: str,
        *,
        project: str,
        cwd: str = ".",
        timeout: int = 120,
        context: str = "",
        cancel_event: threading.Event | None = None,
        isolated_worktree: bool = False,
        approval_granted: bool = False,
        approval_actor: str = "",
        extra_flags: dict[str, str | None] | None = None,
    ) -> ProviderResult:
        return self._invoke(
            prompt,
            mode="execute",
            project=project,
            cwd=cwd,
            timeout=timeout,
            context=context,
            isolated_worktree=isolated_worktree,
            approval_granted=approval_granted,
            approval_actor=approval_actor,
            extra_flags=extra_flags,
            cancel_event=cancel_event,
        )
