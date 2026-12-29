"""Multi-agent routing, 3-stage coordination handoff, parallel execution, and durable quota failover."""

from __future__ import annotations

import concurrent.futures
import re
from typing import Any

from hermes.providers import AgentProvider, ProviderResult
from hermes.redaction import bound_text, redact_text
from hermes.storage import HermesStore
from hermes.telemetry import HermesTracer

ALL_AGENTS = ("claude", "codex", "gemini", "grok", "muse", "local", "antigravity")

AGENT_ALIASES: dict[str, str] = {
    "chatgpt": "codex",
    "gpt": "codex",
    "agy": "gemini",
    "xai": "grok",
    "meta": "muse",
    "ollama": "local",
    "lmstudio": "local",
    "ag": "antigravity",
}

FALLBACK_PRIORITY = ("claude", "gemini", "codex", "local", "grok", "muse", "antigravity")

AGENT_STAGES: dict[str, int] = {
    "gemini": 1,
    "muse": 1,
    "claude": 2,
    "codex": 2,
    "antigravity": 2,
    "grok": 3,
    "local": 3,
}

KEYWORD_ROUTES: tuple[tuple[tuple[str, ...], str], ...] = (
    (("research", "multimodal", "pdf", "image", "diagram", "summarize"), "gemini"),
    (("creative", "brand", "copy", "story", "design direction"), "muse"),
    (("architecture", "refactor", "design", "security", "audit", "plan"), "claude"),
    (("implement", "debug", "test", "fix", "patch", "pytest", "bug"), "codex"),
    (("news", "latest", "current", "trend", "alternative"), "grok"),
    (("private", "offline", "local", "routine", "draft"), "local"),
    (("antigravity", "headless"), "antigravity"),
)

MAX_CONTEXT_TURNS = 8
HANDOFF_SNIPPET_CHARS = 1500


def normalize_agent(name: str) -> str | None:
    low = (name or "").strip().lower().lstrip("@")
    canonical = AGENT_ALIASES.get(low, low)
    return canonical if canonical in ALL_AGENTS else None


def route_message(
    message: str,
    *,
    explicit_agents: list[str] | None = None,
    available_agents: set[str] | None = None,
    exhausted_agents: set[str] | None = None,
) -> list[str]:
    """Resolve target agents from explicit lists, @mentions, @all, @auto, prefixes, or keywords."""
    avail = set(ALL_AGENTS) if available_agents is None else set(available_agents)
    exhausted = set(exhausted_agents or set())

    def filter_eligible(candidates: list[str]) -> list[str]:
        seen: list[str] = []
        for c in candidates:
            norm = normalize_agent(c)
            if norm and norm in avail and norm not in exhausted and norm not in seen:
                seen.append(norm)
        return seen

    if explicit_agents:
        if any(a.strip().lower().lstrip("@") == "all" for a in explicit_agents):
            return filter_eligible(list(FALLBACK_PRIORITY))
        if not any(a.strip().lower().lstrip("@") == "auto" for a in explicit_agents):
            picked = filter_eligible(explicit_agents)
            if picked:
                return picked

    mentions = re.findall(r"@([A-Za-z0-9_\-]+)", message or "")
    if mentions:
        lows = [m.lower() for m in mentions]
        if "all" in lows:
            return filter_eligible(list(FALLBACK_PRIORITY))
        if "auto" not in lows:
            picked = filter_eligible(lows)
            if picked:
                return picked

    prefix_match = re.match(r"^\s*([A-Za-z0-9_\-]+)\s*:", message or "")
    if prefix_match:
        norm = normalize_agent(prefix_match.group(1))
        if norm:
            picked = filter_eligible([norm])
            if picked:
                return picked

    low_msg = (message or "").lower()
    for keywords, target in KEYWORD_ROUTES:
        if any(kw in low_msg for kw in keywords):
            picked = filter_eligible([target])
            if picked:
                return picked

    for candidate in FALLBACK_PRIORITY:
        if candidate in avail and candidate not in exhausted:
            return [candidate]
    return []


def build_coordination_plan(agents: list[str]) -> list[list[str]]:
    """Order selected agents into the 3-stage Hermes coordination pipeline."""
    stages: dict[int, list[str]] = {1: [], 2: [], 3: []}
    for a in agents:
        stages[AGENT_STAGES.get(a, 2)].append(a)
    return [group for _, group in sorted(stages.items()) if group]


def verify_deliverables(results: list[ProviderResult], *, checks_passed: bool | None = None) -> dict[str, Any]:
    """Summarize worker replies without mistaking unverified prose for passing checks."""
    succeeded = [r.agent for r in results if r.ok and r.output.strip()]
    failed = [{"agent": r.agent, "exit_code": r.exit_code, "error": r.error} for r in results if not (r.ok and r.output.strip())]
    completed = bool(succeeded) and not failed
    if checks_passed is None:
        has_check_proof = completed and all(
            isinstance(r.evidence, dict) and r.evidence.get("checks_passed") is True
            for r in results
            if r.ok and r.output.strip()
        )
    else:
        has_check_proof = completed and bool(checks_passed)
    return {
        "verified": has_check_proof,
        "completed": completed,
        "partial": bool(succeeded) and bool(failed),
        "succeeded": succeeded,
        "failed": failed,
    }


def consolidate_response(
    results: list[ProviderResult],
    *,
    node_id: str,
    project: str,
    checks_passed: bool | None = None,
) -> dict[str, Any]:
    """Lead with structured status & evidence summary, separating worker prose in `details`."""
    verification = verify_deliverables(results, checks_passed=checks_passed)
    lines: list[str] = []
    if verification["verified"]:
        status_label = "verified"
    elif verification["completed"]:
        status_label = "unverified"
    elif verification["partial"]:
        status_label = "partial"
    else:
        status_label = "failed"
    lines.append(f"Status: {status_label} | Device: {node_id} | Project: {project or 'default'}")
    for r in results:
        if r.ok and r.output.strip():
            lines.append(f"- @{r.agent} (exit 0, {r.duration_ms}ms): {bound_text(r.output.strip(), 600)}")
        else:
            lines.append(f"- @{r.agent} (FAILED, exit {r.exit_code}): {r.error or 'no output'}")
    return {
        "status": status_label,
        "summary": "\n".join(lines),
        "verification": verification,
        "details": [
            {
                "agent": r.agent,
                "ok": r.ok,
                "exit_code": r.exit_code,
                "output": r.output,
                "error": r.error,
                "quota_exhausted": r.quota_exhausted,
                "duration_ms": r.duration_ms,
                "evidence": r.evidence,
            }
            for r in results
        ],
    }


class MultiAgentRouter:
    """Executes single- or multi-agent turns with staged handoff, parallel mode, and quota failover."""

    def __init__(
        self,
        *,
        providers: dict[str, AgentProvider],
        store: HermesStore,
        tracer: HermesTracer | None = None,
        node_id: str = "mac-studio",
    ) -> None:
        self.providers = dict(providers)
        self.store = store
        self.tracer = tracer or HermesTracer(store)
        self.node_id = node_id

    def _build_context(self, project: str) -> str:
        recent = self.store.get_history(limit=MAX_CONTEXT_TURNS, project=project or None)
        if not recent:
            return ""
        lines = [f"{m['sender']}: {bound_text(m['content'], 300)}" for m in recent]
        return "Recent channel context:\n" + "\n".join(lines)

    def _run_with_failover(
        self,
        agent: str,
        *,
        prompt: str,
        project: str,
        cwd: str,
        timeout: int,
        context: str,
        trace_id: str,
        tried: set[str],
    ) -> ProviderResult:
        current = agent
        failover_from = ""
        while current:
            tried.add(current)
            provider = self.providers.get(current)
            if provider is None:
                return ProviderResult(agent=current, ok=False, exit_code=127, output="", error="provider not registered")
            with self.tracer.span(
                "agent_execute",
                trace_id=trace_id,
                agent=current,
                node_id=self.node_id,
                project=project,
            ) as span:
                res = provider.execute(prompt, project=project, cwd=cwd, timeout=timeout, context=context)
                span.exit_code = res.exit_code
                span.status = "ok" if res.ok else "error"
                if failover_from:
                    span.failover_from = failover_from
            if not res.quota_exhausted:
                if failover_from:
                    res.evidence["failover_from"] = failover_from
                return res

            # Persist quota exhaustion and fail over to next eligible agent in FALLBACK_PRIORITY.
            self.store.mark_agent_exhausted(current, reason=res.error or "quota limit marker matched")
            self.store.append_audit(
                event_type="quota_failover",
                actor="hermes",
                project=project,
                node_id=self.node_id,
                details={"exhausted_agent": current, "reason": res.error},
            )
            exhausted = self.store.exhausted_agents()
            failover_from = current
            next_agent = next(
                (a for a in FALLBACK_PRIORITY if a in self.providers and a not in exhausted and a not in tried),
                None,
            )
            if not next_agent:
                return res
            current = next_agent
        return ProviderResult(agent=agent, ok=False, exit_code=1, output="", error="no eligible agent available")

    def dispatch_turn(
        self,
        *,
        message: str,
        project: str = "",
        cwd: str = ".",
        explicit_agents: list[str] | None = None,
        mode: str = "coordinate",
        timeout: int = 120,
        sender: str = "operator",
        trace_id: str | None = None,
    ) -> dict[str, Any]:
        if mode not in ("coordinate", "parallel"):
            raise ValueError(f"Unsupported execution mode: {mode}")

        with self.tracer.span("dispatch_turn", trace_id=trace_id, node_id=self.node_id, project=project) as root_span:
            tid = root_span.trace_id
            exhausted = self.store.exhausted_agents()
            available = set(self.providers.keys())
            selected = route_message(
                message,
                explicit_agents=explicit_agents,
                available_agents=available,
                exhausted_agents=exhausted,
            )
            self.store.add_message(
                role="user",
                sender=sender,
                content=message,
                project=project,
                node_id=self.node_id,
                trace_id=tid,
            )
            if not selected:
                root_span.status = "error"
                root_span.exit_code = 503
                err = "No available non-exhausted agents to handle request"
                self.store.add_message(role="assistant", sender="hermes", content=err, project=project, node_id=self.node_id, trace_id=tid)
                return {
                    "ok": False,
                    "status": "failed",
                    "node_id": self.node_id,
                    "project": project,
                    "agents": [],
                    "summary": err,
                    "details": [],
                    "trace_id": tid,
                }

            base_context = self._build_context(project)
            results: list[ProviderResult] = []
            tried: set[str] = set()

            if mode == "parallel":
                with concurrent.futures.ThreadPoolExecutor(max_workers=min(5, len(selected))) as pool:
                    futures = [
                        pool.submit(
                            self._run_with_failover,
                            agent,
                            prompt=message,
                            project=project,
                            cwd=cwd,
                            timeout=timeout,
                            context=base_context,
                            trace_id=tid,
                            tried=set(tried),
                        )
                        for agent in selected
                    ]
                    results = [f.result() for f in futures]
            else:
                handoff_snippets: list[str] = []
                for stage_agents in build_coordination_plan(selected):
                    for agent in stage_agents:
                        stage_context = base_context
                        if handoff_snippets:
                            stage_context = (stage_context + "\n\nPrior teammate handoff:\n" + "\n".join(handoff_snippets)).strip()
                        res = self._run_with_failover(
                            agent,
                            prompt=message,
                            project=project,
                            cwd=cwd,
                            timeout=timeout,
                            context=stage_context,
                            trace_id=tid,
                            tried=tried,
                        )
                        results.append(res)
                        if res.ok and res.output.strip():
                            handoff_snippets.append(f"@{res.agent}: {bound_text(redact_text(res.output), HANDOFF_SNIPPET_CHARS)}")

            consolidated = consolidate_response(results, node_id=self.node_id, project=project)
            ok = consolidated["status"] in ("verified", "unverified")
            root_span.status = "ok" if ok else "error"
            root_span.exit_code = 0 if ok else 1

            self.store.add_message(
                role="assistant",
                sender="hermes",
                content=consolidated["summary"],
                project=project,
                node_id=self.node_id,
                details={"details": consolidated["details"], "verification": consolidated["verification"]},
                trace_id=tid,
            )
            return {
                "ok": ok,
                "status": consolidated["status"],
                "node_id": self.node_id,
                "project": project,
                "mode": mode,
                "agents": [r.agent for r in results],
                "summary": consolidated["summary"],
                "verification": consolidated["verification"],
                "details": consolidated["details"],
                "trace_id": tid,
            }
