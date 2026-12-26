"""Optional Antigravity headless subprocess provider adapter (Hermes v1.2 P0 contract).

Implements:
- Explicit binary and flag allowlist (no shell=True, shell-injection rejection)
- Fail-closed permission gate check outside the provider before execution
- Injectable subprocess runner for mocked contract tests before any live invocation
- Timeouts, cooperative cancellation, bounded output, secret redaction, and quota failover signals
- Explicit live_verified=False until authenticated live execution is verified on an approved worker
"""

from __future__ import annotations

import json
import re
import shutil
import threading
import time
import uuid
from typing import Any

from hermes.policy import Decision, PolicyEngine, PolicyRequest
from hermes.providers import (
    AgentProvider,
    ProviderCapabilities,
    ProviderResult,
    SubprocessRunner,
    clean_env,
    default_subprocess_runner,
    detect_quota_exhaustion,
)
from hermes.redaction import bound_text, redact_text

ALLOWED_BINARIES = frozenset({"agy", "antigravity"})
ALLOWED_FLAGS = frozenset({"--headless", "--mode", "--project", "--format", "--max-turns", "--read-only"})
_SHELL_META_RE = re.compile(r"[;&|`$<>()\n\r\x00]")


class AntigravityAdapter(AgentProvider):
    """Fail-closed subprocess adapter for optional Antigravity CLI execution."""

    name = "antigravity"

    def __init__(
        self,
        *,
        binary: str = "agy",
        runner: SubprocessRunner | None = None,
        policy_engine: PolicyEngine | None = None,
        device_id: str = "mac-studio",
        live_enabled: bool = False,
        max_output_chars: int = 4000,
    ) -> None:
        if binary not in ALLOWED_BINARIES:
            raise ValueError(f"Antigravity binary '{binary}' not in explicit allowlist {sorted(ALLOWED_BINARIES)}")
        self.binary = binary
        self.runner = runner or default_subprocess_runner
        self.policy_engine = policy_engine
        self.device_id = device_id
        self.live_enabled = live_enabled
        self.max_output_chars = max_output_chars
        self._active_cancels: dict[str, threading.Event] = {}
        self._lock = threading.Lock()

    def capabilities(self) -> ProviderCapabilities:
        return ProviderCapabilities(
            name=self.name,
            supports_plan=True,
            supports_execute=True,
            supports_cancel=True,
            local_only=False,
            subscription_cli=True,
            # P0 rule: Never claim live integration verified until authenticated live gates pass.
            live_verified=False,
        )

    def health(self) -> dict[str, Any]:
        return {
            "agent": self.name,
            "binary": self.binary,
            "binary_found": bool(shutil.which(self.binary)),
            "live_enabled": self.live_enabled,
            "live_verified": False,
            "available": self.live_enabled or (self.runner is not default_subprocess_runner),
        }

    def cancel(self, run_id: str) -> bool:
        with self._lock:
            ev = self._active_cancels.get(run_id)
            if ev is not None:
                ev.set()
                return True
        return False

    @staticmethod
    def build_argv(
        *,
        binary: str,
        mode: str,
        project: str,
        prompt: str,
        extra_flags: dict[str, str | None] | None = None,
    ) -> list[str]:
        """Construct an allowlisted argv list; reject disallowed flags and shell metacharacters in flags/project."""
        if binary not in ALLOWED_BINARIES:
            raise ValueError(f"Disallowed binary: {binary}")
        if mode not in ("plan", "execute"):
            raise ValueError(f"Unsupported mode: {mode}")
        if not project or _SHELL_META_RE.search(project) or ".." in project or "/" in project or "\\" in project:
            raise ValueError("Unsafe project identifier rejected")
        if "\x00" in prompt:
            raise ValueError("Null byte in prompt rejected")

        argv: list[str] = [binary, "--headless", "--mode", mode, "--project", project, "--format", "json"]
        if mode == "plan":
            argv.append("--read-only")

        for flag, val in (extra_flags or {}).items():
            if flag not in ALLOWED_FLAGS:
                raise ValueError(f"Flag '{flag}' is not in Antigravity argument allowlist")
            if val is not None:
                if _SHELL_META_RE.search(str(val)):
                    raise ValueError(f"Shell metacharacters rejected in value for '{flag}'")
                argv.extend([flag, str(val)])
            else:
                argv.append(flag)

        # Pass prompt strictly as a positional argument after `--`, never interpolated into a shell.
        argv.extend(["--", prompt])
        return argv

    def _check_permission(self, *, mode: str, project: str, cwd: str, approval_granted: bool) -> tuple[bool, str]:
        if self.policy_engine is None:
            return True, "ok"
        action = "chat_read" if mode == "plan" else "chat_execute"
        decision = self.policy_engine.evaluate(
            PolicyRequest(action=action, project=project, device=self.device_id, project_path=cwd)
        )
        if decision.decision == Decision.DENY:
            return False, f"policy denied: {decision.reason}"
        if decision.decision == Decision.REQUIRE_APPROVAL and not approval_granted:
            return False, f"operator approval required: {decision.reason}"
        return True, "ok"

    def _invoke(
        self,
        prompt: str,
        *,
        mode: str,
        project: str,
        cwd: str,
        timeout: int,
        context: str,
        extra_flags: dict[str, str | None] | None = None,
        approval_granted: bool = False,
        cancel_event: threading.Event | None = None,
    ) -> ProviderResult:
        run_id = f"agy-{uuid.uuid4().hex[:10]}"
        t0 = time.perf_counter()

        # Fail closed when live execution is not explicitly enabled and no injected test runner is supplied.
        if self.runner is default_subprocess_runner and not self.live_enabled:
            return ProviderResult(
                agent=self.name,
                ok=False,
                exit_code=126,
                output="",
                error="Antigravity live execution disabled until P0 live verification gates pass",
                duration_ms=round((time.perf_counter() - t0) * 1000.0, 3),
                run_id=run_id,
                evidence={"live_verified": False},
            )

        permitted, perm_reason = self._check_permission(
            mode=mode,
            project=project,
            cwd=cwd,
            approval_granted=approval_granted,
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

        full_prompt = f"{context}\n\n{prompt}".strip() if context else prompt
        try:
            argv = self.build_argv(
                binary=self.binary,
                mode=mode,
                project=project,
                prompt=full_prompt,
                extra_flags=extra_flags,
            )
        except ValueError as exc:
            return ProviderResult(
                agent=self.name,
                ok=False,
                exit_code=2,
                output="",
                error=str(exc),
                duration_ms=round((time.perf_counter() - t0) * 1000.0, 3),
                run_id=run_id,
                evidence={"allowlist_rejected": True},
            )

        ev = cancel_event or threading.Event()
        with self._lock:
            self._active_cancels[run_id] = ev
        try:
            code, stdout, stderr = self.runner(argv, clean_env(), cwd, timeout, ev)
        except Exception as exc:
            return ProviderResult(
                agent=self.name,
                ok=False,
                exit_code=1,
                output="",
                error=redact_text(f"runner exception: {type(exc).__name__}"),
                duration_ms=round((time.perf_counter() - t0) * 1000.0, 3),
                run_id=run_id,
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
                output=bound_text(redact_text(stdout.strip()), self.max_output_chars),
                error=bound_text(redact_text(stderr.strip()), 1000) or f"exit code {code}",
                duration_ms=duration_ms,
                run_id=run_id,
                evidence={"exit_code": code, "live_verified": False},
            )

        # Require valid structured JSON output contract; fail closed on malformed output.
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
                error=f"malformed Antigravity output: {exc}",
                duration_ms=duration_ms,
                run_id=run_id,
                evidence={"malformed_output": True, "live_verified": False},
            )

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
                "mode": mode,
                "files_changed": parsed.get("files_changed", []),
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
            approval_granted=True,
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
        extra_flags: dict[str, str | None] | None = None,
        approval_granted: bool = False,
    ) -> ProviderResult:
        return self._invoke(
            prompt,
            mode="execute",
            project=project,
            cwd=cwd,
            timeout=timeout,
            context=context,
            extra_flags=extra_flags,
            approval_granted=approval_granted,
            cancel_event=cancel_event,
        )
