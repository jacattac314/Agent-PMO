"""Vendor-neutral agent provider interface, subscription-first clean_env(), and direct/local adapters."""

from __future__ import annotations

import abc
import json
import os
import shutil
import subprocess
import threading
import time
import urllib.error
import urllib.request
import uuid
from dataclasses import dataclass, field
from typing import Any, Callable

from hermes.redaction import bound_text, redact_text

# ADR 0002: Strip API keys before launching subscription CLIs to prevent unintended metered billing.
STRIPPED_API_KEY_VARS = (
    "ANTHROPIC_API_KEY",
    "OPENAI_API_KEY",
    "GEMINI_API_KEY",
    "GOOGLE_API_KEY",
    "CLAUDE_API_KEY",
    "XAI_API_KEY",
)

# Agents never need these, so they never see them.
HERMES_SECRET_VARS = ("ASANA_ACCESS_TOKEN", "HERMES_ACCESS_TOKEN", "NODE_AUTH_TOKEN", "NTFY_AUTH_TOKEN", "GH_TOKEN", "GITHUB_TOKEN",
                      "HERMES_GITHUB_READONLY_TOKEN")

LIMIT_MARKERS = (
    "rate limit",
    "usage limit",
    "quota exceeded",
    "too many requests",
    "http 429",
    "429 too many",
    "limit reached",
    "plan limit",
    "exhausted",
    "try again later",
)


def clean_env(base_env: dict[str, str] | None = None) -> dict[str, str]:
    """Return an environment without metered provider API keys or Hermes's own secrets."""
    env = dict(os.environ if base_env is None else base_env)
    for var in (*STRIPPED_API_KEY_VARS, *HERMES_SECRET_VARS):
        env.pop(var, None)
    return env


def detect_quota_exhaustion(text: str) -> bool:
    low = (text or "").lower()
    return any(marker in low for marker in LIMIT_MARKERS)


@dataclass(frozen=True)
class ProviderCapabilities:
    name: str
    supports_plan: bool = True
    supports_execute: bool = True
    supports_cancel: bool = True
    local_only: bool = False
    subscription_cli: bool = True
    live_verified: bool = False


@dataclass
class ProviderResult:
    agent: str
    ok: bool
    exit_code: int
    output: str
    error: str = ""
    quota_exhausted: bool = False
    cancelled: bool = False
    duration_ms: float = 0.0
    run_id: str = field(default_factory=lambda: f"run-{uuid.uuid4().hex[:10]}")
    evidence: dict[str, Any] = field(default_factory=dict)


class AgentProvider(abc.ABC):
    """Vendor-neutral contract implemented by direct CLIs, local models, and optional adapters."""

    name: str

    @abc.abstractmethod
    def capabilities(self) -> ProviderCapabilities:
        raise NotImplementedError

    @abc.abstractmethod
    def health(self) -> dict[str, Any]:
        raise NotImplementedError

    @abc.abstractmethod
    def plan(
        self,
        prompt: str,
        *,
        project: str,
        cwd: str = ".",
        timeout: int = 60,
        context: str = "",
    ) -> ProviderResult:
        raise NotImplementedError

    @abc.abstractmethod
    def execute(
        self,
        prompt: str,
        *,
        project: str,
        cwd: str = ".",
        timeout: int = 120,
        context: str = "",
        cancel_event: threading.Event | None = None,
    ) -> ProviderResult:
        raise NotImplementedError

    def cancel(self, run_id: str) -> bool:
        return False


SubprocessRunner = Callable[[list[str], dict[str, str], str, int, threading.Event | None], tuple[int, str, str]]


def default_subprocess_runner(
    argv: list[str],
    env: dict[str, str],
    cwd: str,
    timeout: int,
    cancel_event: threading.Event | None = None,
) -> tuple[int, str, str]:
    """Safe subprocess invocation with shell=False, timeout, and cooperative cancellation."""
    if cancel_event is not None and cancel_event.is_set():
        return 130, "", "cancelled before start"
    proc = subprocess.Popen(
        argv,
        cwd=cwd,
        env=env,
        stdout=subprocess.PIPE,
        stderr=subprocess.PIPE,
        text=True,
        shell=False,
    )
    deadline = time.monotonic() + max(1, timeout)
    while proc.poll() is None:
        if cancel_event is not None and cancel_event.is_set():
            proc.terminate()
            try:
                out, err = proc.communicate(timeout=2)
            except subprocess.TimeoutExpired:
                proc.kill()
                out, err = proc.communicate()
            return 130, out, err or "cancelled"
        if time.monotonic() >= deadline:
            proc.terminate()
            try:
                out, err = proc.communicate(timeout=2)
            except subprocess.TimeoutExpired:
                proc.kill()
                out, err = proc.communicate()
            return 124, out, err or f"timed out after {timeout}s"
        time.sleep(0.05)
    out, err = proc.communicate()
    return int(proc.returncode or 0), out, err


class SubscriptionCLIProvider(AgentProvider):
    """Runs an official agent CLI using clean_env() so consumer subscriptions are used without metered APIs."""

    def __init__(
        self,
        *,
        name: str,
        binary: str,
        base_args: list[str] | None = None,
        plan_args: list[str] | None = None,
        runner: SubprocessRunner | None = None,
        max_output_chars: int = 4000,
    ) -> None:
        self.name = name
        self.binary = binary
        self.base_args = list(base_args or [])
        # Planning and review can run with narrower rights than execution.
        self.plan_args = list(plan_args) if plan_args is not None else self.base_args
        self.runner = runner or default_subprocess_runner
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
            live_verified=bool(shutil.which(self.binary)),
        )

    def health(self) -> dict[str, Any]:
        resolved = shutil.which(self.binary)
        return {
            "agent": self.name,
            "available": bool(resolved),
            "binary": self.binary,
            "subscription_first": True,
        }

    def cancel(self, run_id: str) -> bool:
        with self._lock:
            ev = self._active_cancels.get(run_id)
            if ev is not None:
                ev.set()
                return True
        return False

    def _run(
        self,
        prompt: str,
        *,
        mode: str,
        project: str,
        cwd: str,
        timeout: int,
        context: str,
        cancel_event: threading.Event | None = None,
    ) -> ProviderResult:
        run_id = f"run-{uuid.uuid4().hex[:10]}"
        ev = cancel_event or threading.Event()
        with self._lock:
            self._active_cancels[run_id] = ev
        full_prompt = f"{context}\n\n[{mode.upper()}][project={project}]\n{prompt}".strip()
        argv = [self.binary, *(self.plan_args if mode == "plan" else self.base_args), full_prompt]
        env = clean_env()
        t0 = time.perf_counter()
        try:
            code, stdout, stderr = self.runner(argv, env, cwd, timeout, ev)
        except FileNotFoundError:
            return ProviderResult(
                agent=self.name,
                ok=False,
                exit_code=127,
                output="",
                error=f"CLI binary '{self.binary}' not installed",
                duration_ms=round((time.perf_counter() - t0) * 1000.0, 3),
                run_id=run_id,
            )
        except Exception as exc:
            return ProviderResult(
                agent=self.name,
                ok=False,
                exit_code=1,
                output="",
                error=redact_text(f"{type(exc).__name__}: {exc}"),
                duration_ms=round((time.perf_counter() - t0) * 1000.0, 3),
                run_id=run_id,
            )
        finally:
            with self._lock:
                self._active_cancels.pop(run_id, None)

        duration_ms = round((time.perf_counter() - t0) * 1000.0, 3)
        combined = f"{stdout}\n{stderr}".strip()
        redacted_out = bound_text(redact_text(stdout.strip()), self.max_output_chars)
        redacted_err = bound_text(redact_text(stderr.strip()), 1000)
        exhausted = detect_quota_exhaustion(combined)
        cancelled = code == 130 or ev.is_set()
        ok = code == 0 and bool(redacted_out) and not exhausted and not cancelled
        return ProviderResult(
            agent=self.name,
            ok=ok,
            exit_code=code,
            output=redacted_out,
            error="" if ok else (redacted_err or ("quota exhausted" if exhausted else f"exit code {code}")),
            quota_exhausted=exhausted,
            cancelled=cancelled,
            duration_ms=duration_ms,
            run_id=run_id,
            evidence={"binary": self.binary, "mode": mode, "exit_code": code, "subscription_clean_env": True},
        )

    def plan(self, prompt: str, *, project: str, cwd: str = ".", timeout: int = 60, context: str = "") -> ProviderResult:
        return self._run(prompt, mode="plan", project=project, cwd=cwd, timeout=timeout, context=context)

    def execute(
        self,
        prompt: str,
        *,
        project: str,
        cwd: str = ".",
        timeout: int = 120,
        context: str = "",
        cancel_event: threading.Event | None = None,
    ) -> ProviderResult:
        return self._run(
            prompt,
            mode="execute",
            project=project,
            cwd=cwd,
            timeout=timeout,
            context=context,
            cancel_event=cancel_event,
        )


class LocalModelProvider(AgentProvider):
    """Zero-cost local model provider auto-probing Ollama (:11434) and LM Studio (:1234)."""

    name = "local"

    def __init__(
        self,
        *,
        ollama_url: str = "http://127.0.0.1:11434",
        lmstudio_url: str = "http://127.0.0.1:1234",
        model: str = "llama3.2",
        http_fn: Callable[[str, bytes | None, int], tuple[int, str]] | None = None,
    ) -> None:
        self.ollama_url = ollama_url.rstrip("/")
        self.lmstudio_url = lmstudio_url.rstrip("/")
        self.model = model
        self.http_fn = http_fn or self._default_http

    @staticmethod
    def _default_http(url: str, body: bytes | None, timeout: int) -> tuple[int, str]:
        req = urllib.request.Request(
            url,
            data=body,
            headers={"Content-Type": "application/json"} if body is not None else {},
            method="POST" if body is not None else "GET",
        )
        with urllib.request.urlopen(req, timeout=timeout) as resp:
            return int(resp.status), resp.read().decode("utf-8", errors="replace")

    def capabilities(self) -> ProviderCapabilities:
        return ProviderCapabilities(
            name=self.name,
            supports_plan=True,
            supports_execute=True,
            supports_cancel=False,
            local_only=True,
            subscription_cli=False,
            live_verified=False,
        )

    def health(self) -> dict[str, Any]:
        for backend, probe_url in (
            ("ollama", f"{self.ollama_url}/api/tags"),
            ("lmstudio", f"{self.lmstudio_url}/v1/models"),
        ):
            try:
                status, _ = self.http_fn(probe_url, None, 2)
                if 200 <= status < 300:
                    return {"agent": self.name, "available": True, "backend": backend, "local_only": True}
            except Exception:
                continue
        return {"agent": self.name, "available": False, "backend": "none", "local_only": True}

    def _invoke(self, prompt: str, *, mode: str, project: str, timeout: int, context: str) -> ProviderResult:
        t0 = time.perf_counter()
        full_prompt = f"{context}\n\n[{mode.upper()}][project={project}]\n{prompt}".strip()
        payload = json.dumps({"model": self.model, "prompt": full_prompt, "stream": False}).encode("utf-8")
        try:
            status, body = self.http_fn(f"{self.ollama_url}/api/generate", payload, timeout)
            data = json.loads(body) if body else {}
            text = bound_text(redact_text(str(data.get("response", "")).strip()), 4000)
            ok = 200 <= status < 300 and bool(text)
            return ProviderResult(
                agent=self.name,
                ok=ok,
                exit_code=0 if ok else 1,
                output=text,
                error="" if ok else f"local model HTTP {status}",
                duration_ms=round((time.perf_counter() - t0) * 1000.0, 3),
                evidence={"backend": "ollama", "model": self.model},
            )
        except Exception as exc:
            return ProviderResult(
                agent=self.name,
                ok=False,
                exit_code=1,
                output="",
                error=redact_text(f"local model unavailable: {type(exc).__name__}"),
                duration_ms=round((time.perf_counter() - t0) * 1000.0, 3),
            )

    def plan(self, prompt: str, *, project: str, cwd: str = ".", timeout: int = 60, context: str = "") -> ProviderResult:
        return self._invoke(prompt, mode="plan", project=project, timeout=timeout, context=context)

    def execute(
        self,
        prompt: str,
        *,
        project: str,
        cwd: str = ".",
        timeout: int = 120,
        context: str = "",
        cancel_event: threading.Event | None = None,
    ) -> ProviderResult:
        return self._invoke(prompt, mode="execute", project=project, timeout=timeout, context=context)


class FakeProvider(AgentProvider):
    """Deterministic fake provider for zero-cost testing, dry runs, and failover drills."""

    def __init__(
        self,
        name: str,
        *,
        handler: Callable[[str, str, str], ProviderResult] | None = None,
        available: bool = True,
    ) -> None:
        self.name = name
        self.handler = handler
        self.available = available
        self.calls: list[dict[str, Any]] = []

    def capabilities(self) -> ProviderCapabilities:
        return ProviderCapabilities(
            name=self.name,
            supports_plan=True,
            supports_execute=True,
            supports_cancel=True,
            local_only=True,
            subscription_cli=False,
            live_verified=False,
        )

    def health(self) -> dict[str, Any]:
        return {"agent": self.name, "available": self.available, "fake": True}

    def _dispatch(self, mode: str, prompt: str, project: str, context: str) -> ProviderResult:
        self.calls.append({"mode": mode, "prompt": prompt, "project": project, "context": context})
        if self.handler is not None:
            return self.handler(mode, prompt, project)
        return ProviderResult(
            agent=self.name,
            ok=True,
            exit_code=0,
            output=redact_text(f"[{self.name}:{mode}] handled '{prompt[:120]}' for {project}"),
            evidence={"fake": True, "mode": mode},
        )

    def plan(self, prompt: str, *, project: str, cwd: str = ".", timeout: int = 60, context: str = "") -> ProviderResult:
        return self._dispatch("plan", prompt, project, context)

    def execute(
        self,
        prompt: str,
        *,
        project: str,
        cwd: str = ".",
        timeout: int = 120,
        context: str = "",
        cancel_event: threading.Event | None = None,
    ) -> ProviderResult:
        if cancel_event is not None and cancel_event.is_set():
            return ProviderResult(agent=self.name, ok=False, exit_code=130, output="", error="cancelled", cancelled=True)
        return self._dispatch("execute", prompt, project, context)
