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
import urllib.parse
import urllib.request
import uuid
from dataclasses import dataclass, field
from pathlib import Path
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


def _drain_stream(stream: Any, chunks: list[str], max_bytes: int) -> None:
    """Drain a subprocess pipe concurrently so >64KB output never deadlocks."""
    captured = 0
    try:
        while True:
            chunk = stream.read(8192)
            if not chunk:
                break
            if captured < max_bytes:
                remaining = max_bytes - captured
                chunks.append(chunk[:remaining])
                captured += len(chunk)
    except Exception:
        pass
    finally:
        try:
            stream.close()
        except Exception:
            pass


def default_subprocess_runner(
    argv: list[str],
    env: dict[str, str],
    cwd: str,
    timeout: int,
    cancel_event: threading.Event | None = None,
    *,
    sandbox_policy: Any | None = None,
    max_capture_bytes: int = 2 * 1024 * 1024,
) -> tuple[int, str, str]:
    """Safe subprocess invocation with shell=False, non-deadlocking pipe drain, timeout, cancellation, and optional sandbox."""
    if cancel_event is not None and cancel_event.is_set():
        return 130, "", "cancelled before start"

    run_argv = list(argv)
    cleanup_cfg: Path | None = None
    if sandbox_policy is not None:
        from hermes.sandbox import wrap_command

        run_argv, _, cleanup_cfg = wrap_command(run_argv, sandbox_policy)

    try:
        proc = subprocess.Popen(
            run_argv,
            cwd=cwd,
            env=env,
            stdin=subprocess.DEVNULL,  # Codex waits for piped input to end before it starts
            stdout=subprocess.PIPE,
            stderr=subprocess.PIPE,
            text=True,
            shell=False,
        )
        out_chunks: list[str] = []
        err_chunks: list[str] = []
        t_out = threading.Thread(target=_drain_stream, args=(proc.stdout, out_chunks, max_capture_bytes), daemon=True)
        t_err = threading.Thread(target=_drain_stream, args=(proc.stderr, err_chunks, max_capture_bytes), daemon=True)
        t_out.start()
        t_err.start()

        deadline = time.monotonic() + max(1, timeout)
        cancelled = False
        timed_out = False
        while proc.poll() is None:
            if cancel_event is not None and cancel_event.is_set():
                cancelled = True
                proc.terminate()
                break
            if time.monotonic() >= deadline:
                timed_out = True
                proc.terminate()
                break
            time.sleep(0.02)

        if cancelled or timed_out:
            try:
                proc.wait(timeout=2)
            except subprocess.TimeoutExpired:
                proc.kill()
                proc.wait(timeout=2)

        t_out.join(timeout=2)
        t_err.join(timeout=2)
        out = "".join(out_chunks)
        err = "".join(err_chunks)
        if cancelled:
            return 130, out, err or "cancelled"
        if timed_out:
            return 124, out, err or f"timed out after {timeout}s"
        return int(proc.returncode or 0), out, err
    finally:
        if cleanup_cfg is not None:
            cleanup_cfg.unlink(missing_ok=True)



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
        sandbox_domains: tuple[str, ...] | None = None,
        sandbox_mode: str | None = None,
    ) -> None:
        self.name = name
        self.binary = binary
        self.base_args = list(base_args or [])
        # Planning and review can run with narrower rights than execution.
        self.plan_args = list(plan_args) if plan_args is not None else self.base_args
        self.runner = runner or default_subprocess_runner
        self.max_output_chars = max_output_chars
        self.sandbox_domains = tuple(sandbox_domains) if sandbox_domains is not None else None
        self.sandbox_mode = sandbox_mode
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
        sandbox_policy = None
        if self.sandbox_domains is not None:
            from hermes.kernel.sandbox import SandboxPolicy, resolve_sandbox_mode

            sandbox_policy = SandboxPolicy(
                worktree_path=Path(cwd),
                mode=resolve_sandbox_mode(self.sandbox_mode),
                allow_network_domains=self.sandbox_domains,
            )
        t0 = time.perf_counter()
        try:
            if sandbox_policy is not None and self._runner_accepts_sandbox_policy():
                code, stdout, stderr = self.runner(argv, env, cwd, timeout, ev, sandbox_policy=sandbox_policy)  # type: ignore[call-arg]
            else:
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
        exhausted = (code != 0 or not redacted_out) and detect_quota_exhaustion(combined)
        cancelled = code == 130 or ev.is_set()
        ok = code == 0 and bool(redacted_out) and not exhausted and not cancelled
        evidence: dict[str, Any] = {
            "binary": self.binary,
            "mode": mode,
            "exit_code": code,
            "subscription_clean_env": True,
        }
        if sandbox_policy is not None:
            evidence["sandbox_domains"] = list(sandbox_policy.allow_network_domains)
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
            evidence=evidence,
        )

    def _runner_accepts_sandbox_policy(self) -> bool:
        if self.runner is default_subprocess_runner:
            return True
        import inspect

        try:
            sig = inspect.signature(self.runner)
        except (TypeError, ValueError):
            return False
        for param in sig.parameters.values():
            if param.name == "sandbox_policy" or param.kind == inspect.Parameter.VAR_KEYWORD:
                return True
        return False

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


_LOCAL_HOSTS = frozenset({"127.0.0.1", "localhost", "::1"})


def _validate_local_endpoint(url: str, *, allow_non_loopback: bool = False) -> str:
    """Enforce ADR 0002 / local-only privacy: LocalModelProvider targets loopback by default."""
    cleaned = (url or "").strip().rstrip("/")
    parsed = urllib.parse.urlparse(cleaned)
    if parsed.scheme not in ("http", "https"):
        raise ValueError(f"Unsupported local model scheme in '{cleaned}'")
    host = (parsed.hostname or "").lower()
    if not allow_non_loopback and host not in _LOCAL_HOSTS:
        raise ValueError(f"LocalModelProvider refuses non-loopback host '{host}' (set allow_non_loopback=True only for private tailnet)")
    return cleaned


class LocalModelProvider(AgentProvider):
    """Zero-cost local model provider supporting Ollama (:11434) `/api/chat` tool loops, JSON Schema, and LM Studio (:1234)."""

    name = "local"

    def __init__(
        self,
        *,
        ollama_url: str = "http://127.0.0.1:11434",
        lmstudio_url: str = "http://127.0.0.1:1234",
        model: str | None = None,
        http_fn: Callable[[str, bytes | None, int], tuple[int, str]] | None = None,
        mcp_gateway: Any | None = None,
        max_tool_rounds: int = 4,
        allow_non_loopback: bool = False,
    ) -> None:
        self.ollama_url = _validate_local_endpoint(ollama_url, allow_non_loopback=allow_non_loopback)
        self.lmstudio_url = _validate_local_endpoint(lmstudio_url, allow_non_loopback=allow_non_loopback)
        self.model = (model or os.environ.get("HERMES_LOCAL_MODEL", "qwen3:30b")).strip() or "qwen3:30b"
        self.http_fn = http_fn or self._default_http
        self.mcp_gateway = mcp_gateway
        self.max_tool_rounds = max(1, min(int(max_tool_rounds), 8))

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
                    return {
                        "agent": self.name,
                        "available": True,
                        "backend": backend,
                        "model": self.model,
                        "tools_enabled": self.mcp_gateway is not None,
                        "local_only": True,
                    }
            except Exception:
                continue
        return {
            "agent": self.name,
            "available": False,
            "backend": "none",
            "model": self.model,
            "tools_enabled": self.mcp_gateway is not None,
            "local_only": True,
        }

    def _invoke_ollama_chat(
        self,
        full_prompt: str,
        *,
        timeout: int,
        json_schema: dict[str, Any] | None = None,
    ) -> tuple[bool, str, int, list[dict[str, Any]]]:
        """Run Ollama `/api/chat` with optional JSON Schema `format` and bounded policy-gated MCP tool loop."""
        messages: list[dict[str, Any]] = [{"role": "user", "content": full_prompt}]
        tools = self.mcp_gateway.list_tools() if (self.mcp_gateway is not None and json_schema is None) else None
        tool_trace: list[dict[str, Any]] = []

        for _ in range(self.max_tool_rounds):
            req_body: dict[str, Any] = {"model": self.model, "messages": messages, "stream": False}
            if tools:
                req_body["tools"] = tools
            if json_schema is not None:
                req_body["format"] = json_schema
            payload = json.dumps(req_body).encode("utf-8")
            status, body = self.http_fn(f"{self.ollama_url}/api/chat", payload, timeout)
            if not (200 <= status < 300):
                return False, "", status, tool_trace
            data = json.loads(body) if body else {}
            msg = data.get("message") or {}
            tool_calls = msg.get("tool_calls") or []
            if tool_calls and self.mcp_gateway is not None:
                messages.append(msg)
                for call in tool_calls[:4]:
                    fn = call.get("function") or {}
                    fn_name = str(fn.get("name", ""))
                    raw_args = fn.get("arguments") or {}
                    if isinstance(raw_args, str):
                        try:
                            raw_args = json.loads(raw_args)
                        except Exception:
                            raw_args = {}
                    res = self.mcp_gateway.call_tool(fn_name, raw_args, actor="local")
                    tool_trace.append({"tool": fn_name, "ok": bool(res.get("ok"))})
                    messages.append({"role": "tool", "name": fn_name, "content": json.dumps(res, separators=(",", ":"))})
                continue
            content = str(msg.get("content") or data.get("response") or "").strip()
            return bool(content), content, status, tool_trace

        return False, "", 200, tool_trace

    def _invoke_lmstudio_chat(self, full_prompt: str, *, timeout: int) -> tuple[bool, str, int]:
        """Fallback to LM Studio OpenAI-compatible local `/v1/chat/completions`."""
        payload = json.dumps(
            {
                "model": self.model,
                "messages": [{"role": "user", "content": full_prompt}],
                "stream": False,
            }
        ).encode("utf-8")
        status, body = self.http_fn(f"{self.lmstudio_url}/v1/chat/completions", payload, timeout)
        if not (200 <= status < 300):
            return False, "", status
        data = json.loads(body) if body else {}
        choices = data.get("choices") or []
        content = str(((choices[0] if choices else {}).get("message") or {}).get("content", "")).strip()
        return bool(content), content, status

    def invoke_structured(
        self,
        prompt: str,
        *,
        schema: dict[str, Any],
        project: str = "",
        timeout: int = 60,
        context: str = "",
    ) -> dict[str, Any] | None:
        """Request schema-constrained JSON output from local Ollama (ideal for DAG planning on `qwen3:30b`)."""
        full_prompt = f"{context}\n\n[PLAN][project={project}]\n{prompt}".strip()
        try:
            ok, content, _, _ = self._invoke_ollama_chat(full_prompt, timeout=timeout, json_schema=schema)
            if not ok or not content:
                return None
            parsed = json.loads(content)
            return parsed if isinstance(parsed, dict) else None
        except Exception:
            return None

    def _invoke(self, prompt: str, *, mode: str, project: str, timeout: int, context: str) -> ProviderResult:
        t0 = time.perf_counter()
        full_prompt = f"{context}\n\n[{mode.upper()}][project={project}]\n{prompt}".strip()
        # 1. Prefer Ollama `/api/chat` (supports bounded MCP tools + modern chat templates).
        try:
            ok, content, status, tool_trace = self._invoke_ollama_chat(full_prompt, timeout=timeout)
            if ok:
                return ProviderResult(
                    agent=self.name,
                    ok=True,
                    exit_code=0,
                    output=bound_text(redact_text(content), 4000),
                    duration_ms=round((time.perf_counter() - t0) * 1000.0, 3),
                    evidence={"backend": "ollama-chat", "model": self.model, "tool_calls": tool_trace},
                )
        except Exception:
            pass

        # 2. Fallback to LM Studio local `/v1/chat/completions`.
        try:
            ok, content, status = self._invoke_lmstudio_chat(full_prompt, timeout=timeout)
            if ok:
                return ProviderResult(
                    agent=self.name,
                    ok=True,
                    exit_code=0,
                    output=bound_text(redact_text(content), 4000),
                    duration_ms=round((time.perf_counter() - t0) * 1000.0, 3),
                    evidence={"backend": "lmstudio", "model": self.model},
                )
        except Exception:
            pass

        # 3. Legacy Ollama `/api/generate` compatibility fallback.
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
