"""Policy-gated Hermes MCP Tool Gateway (`hermes-tools-mcp`) & hardened external MCP configs.

Exposes 4 strictly bounded, read/verify-only tools through `PolicyEngine` and
`redact_text()` outside the model (ADR 0004):
  1. `run_project_checks`   -> operator-configured checks inside a verified project/worktree
  2. `worktree_diff_status` -> bounded diff + check summary for an active worktree
  3. `search_hermes_memory` -> SQLite FTS5 search across redacted transcripts/checklists
  4. `get_pr_checks`        -> read-only GitHub PR check summary (allowlisted repos only)

Works both:
- In-process with zero third-party deps (callable by `LocalModelProvider` tool loops), and
- Mounted as a real MCP server when `fastmcp` (`PrefectHQ/fastmcp`) is installed.
"""

from __future__ import annotations

from pathlib import Path
from typing import Any

from hermes.github_readonly import GitHubReadOnlyClient
from hermes.policy import Decision, PolicyEngine, PolicyRequest, resolve_project_by_name
from hermes.redaction import bound_text, redact_structure, redact_text
from hermes.storage import HermesStore
from hermes.worktree import WorktreeManager, run_trusted_checks


TOOL_SCHEMAS: list[dict[str, Any]] = [
    {
        "type": "function",
        "function": {
            "name": "run_project_checks",
            "description": "Run operator-configured test/lint check commands for an authorized project and return redacted pass/fail evidence.",
            "parameters": {
                "type": "object",
                "properties": {
                    "project": {"type": "string", "description": "Authorized project name"},
                },
                "required": ["project"],
            },
        },
    },
    {
        "type": "function",
        "function": {
            "name": "worktree_diff_status",
            "description": "Inspect bounded git diff summary and verification status for an active Hermes worktree.",
            "parameters": {
                "type": "object",
                "properties": {
                    "worktree_id": {"type": "string", "description": "Worktree ID (e.g. wt-xxxxxxxxxx)"},
                    "include_patch": {"type": "boolean", "description": "Include bounded unified diff text"},
                },
                "required": ["worktree_id"],
            },
        },
    },
    {
        "type": "function",
        "function": {
            "name": "search_hermes_memory",
            "description": "Search local SQLite FTS5 transcripts and checklists for prior decisions and context.",
            "parameters": {
                "type": "object",
                "properties": {
                    "query": {"type": "string", "description": "Full-text search query"},
                    "project": {"type": "string", "description": "Optional project filter"},
                    "limit": {"type": "integer", "description": "Max results (1-20)"},
                },
                "required": ["query"],
            },
        },
    },
    {
        "type": "function",
        "function": {
            "name": "get_pr_checks",
            "description": "Fetch read-only GitHub PR check status from an allowlisted repository.",
            "parameters": {
                "type": "object",
                "properties": {
                    "repo": {"type": "string", "description": "Repository in owner/name format"},
                    "pr": {"type": "integer", "description": "Pull request number"},
                },
                "required": ["repo", "pr"],
            },
        },
    },
]

_TOOL_ACTION_MAP: dict[str, str] = {
    "run_project_checks": "run_tests",
    "worktree_diff_status": "git_status",
    "search_hermes_memory": "search",
    "get_pr_checks": "pr_status_read",
}


class HermesMCPGateway:
    """Deterministic, policy-gated local tool gateway shared by MCP clients and local Ollama loops."""

    def __init__(
        self,
        *,
        store: HermesStore,
        policy: PolicyEngine,
        allowed_roots: list[str | Path],
        device_id: str = "mac-studio",
        worktrees: WorktreeManager | None = None,
        project_checks: dict[str, list[list[str]]] | None = None,
        github_client: GitHubReadOnlyClient | None = None,
    ) -> None:
        self.store = store
        self.policy = policy
        self.allowed_roots = [Path(r) for r in allowed_roots]
        self.device_id = device_id
        self.worktrees = worktrees
        self.project_checks = {k: list(v) for k, v in (project_checks or {}).items()}
        self.github_client = github_client

    def list_tools(self) -> list[dict[str, Any]]:
        """Return OpenAI/Ollama-compatible tool schemas (strictly bounded read/verify budget)."""
        return list(TOOL_SCHEMAS)

    def call_tool(
        self,
        name: str,
        arguments: dict[str, Any] | None = None,
        *,
        actor: str = "local",
    ) -> dict[str, Any]:
        """Execute one bounded tool after PolicyEngine authorization and output redaction."""
        args = dict(arguments or {})
        action = _TOOL_ACTION_MAP.get(name)
        if not action:
            return {"ok": False, "denied": True, "error": f"unsupported or non-read-only MCP tool '{name}'"}

        project = str(args.get("project") or "default").strip()
        if name == "worktree_diff_status" and self.worktrees is not None:
            wt = self.store.get_worktree(str(args.get("worktree_id", "")))
            if wt:
                project = wt["project"]
        elif name == "get_pr_checks":
            repo_raw = str(args.get("repo", "")).strip()
            project = repo_raw.split("/")[-1] if "/" in repo_raw else (repo_raw or "github")

        pol = self.policy.evaluate(
            PolicyRequest(action=action, project=project, device=self.device_id, actor=actor)
        )
        if pol.decision != Decision.ALLOW:
            self.store.append_audit(
                event_type="mcp_tool_blocked",
                actor=actor,
                project=project,
                node_id=self.device_id,
                details={"tool": name, "decision": pol.decision.value, "reason": pol.reason},
            )
            return {"ok": False, "denied": True, "decision": pol.decision.value, "error": pol.reason}

        try:
            if name == "run_project_checks":
                result = self._run_project_checks(project)
            elif name == "worktree_diff_status":
                result = self._worktree_diff_status(
                    str(args.get("worktree_id", "")),
                    include_patch=bool(args.get("include_patch", False)),
                )
            elif name == "search_hermes_memory":
                result = self._search_memory(
                    str(args.get("query", "")),
                    project=args.get("project"),
                    limit=int(args.get("limit", 10)),
                )
            elif name == "get_pr_checks":
                result = self._get_pr_checks(str(args.get("repo", "")), int(args.get("pr", 0)))
            else:
                result = {"ok": False, "error": "unknown tool"}
        except Exception as exc:
            result = {"ok": False, "error": redact_text(f"{type(exc).__name__}: {exc}")}

        safe_result = redact_structure(result, strip_sensitive_keys=True, max_str_chars=2500)
        self.store.append_audit(
            event_type="mcp_tool_called",
            actor=actor,
            project=project,
            node_id=self.device_id,
            details={"tool": name, "ok": bool(safe_result.get("ok"))},
        )
        return safe_result

    def _run_project_checks(self, project: str) -> dict[str, Any]:
        ok_proj, proj_path, reason = resolve_project_by_name(project, self.allowed_roots)
        if not ok_proj or proj_path is None:
            return {"ok": False, "error": reason}
        commands = self.project_checks.get(project, [])
        if not commands:
            return {"ok": False, "error": f"no operator-configured checks for project '{project}'"}
        ev = run_trusted_checks(proj_path, commands)
        return {"ok": bool(ev.get("passed")), "project": project, "evidence": ev}

    def _worktree_diff_status(self, worktree_id: str, *, include_patch: bool) -> dict[str, Any]:
        wt = self.store.get_worktree(worktree_id)
        if not wt:
            return {"ok": False, "error": f"unknown worktree_id '{worktree_id}'"}
        out: dict[str, Any] = {
            "ok": True,
            "worktree_id": worktree_id,
            "project": wt["project"],
            "branch": wt["branch"],
            "status": wt["status"],
            "diff_summary": bound_text(redact_text(str(wt.get("diff_summary", ""))), 2000),
            "checks_passed": bool((wt.get("check_evidence") or {}).get("passed")),
        }
        if include_patch and self.worktrees is not None:
            out["unified_diff"] = self.worktrees.get_unified_diff(worktree_id, max_chars=4000)
        return out

    def _search_memory(self, query: str, *, project: str | None, limit: int) -> dict[str, Any]:
        q = query.strip()
        if not q:
            return {"ok": False, "error": "query must not be empty"}
        capped = max(1, min(int(limit), 20))
        rows = self.store.search(q, scope="all", project=project, limit=capped)
        total = sum(len(v) for v in rows.values() if isinstance(v, list)) if isinstance(rows, dict) else len(rows)
        return {"ok": True, "query": q, "count": total, "results": rows}

    def _get_pr_checks(self, repo: str, pr: int) -> dict[str, Any]:
        if self.github_client is None:
            return {"ok": False, "error": "GitHub read-only client not configured"}
        if pr < 1:
            return {"ok": False, "error": "pr must be >= 1"}
        summary = self.github_client.get_pr_check_summary(repo, pr)
        return {"ok": True, **summary}

    def build_fastmcp_server(self, name: str = "hermes-tools-mcp") -> Any:
        """Build an optional `FastMCP` server wrapping this gateway (requires `pip install fastmcp`)."""
        try:
            from fastmcp import FastMCP  # type: ignore[import-not-found]
        except ImportError as exc:  # pragma: no cover - optional dependency
            raise RuntimeError("fastmcp is not installed; install with `pip install 'hermes-pmo[mcp]'`") from exc

        mcp = FastMCP(name)

        @mcp.tool()
        def run_project_checks(project: str) -> dict[str, Any]:
            return self.call_tool("run_project_checks", {"project": project}, actor="mcp-client")

        @mcp.tool()
        def worktree_diff_status(worktree_id: str, include_patch: bool = False) -> dict[str, Any]:
            return self.call_tool(
                "worktree_diff_status",
                {"worktree_id": worktree_id, "include_patch": include_patch},
                actor="mcp-client",
            )

        @mcp.tool()
        def search_hermes_memory(query: str, project: str | None = None, limit: int = 10) -> dict[str, Any]:
            return self.call_tool(
                "search_hermes_memory",
                {"query": query, "project": project, "limit": limit},
                actor="mcp-client",
            )

        @mcp.tool()
        def get_pr_checks(repo: str, pr: int) -> dict[str, Any]:
            return self.call_tool("get_pr_checks", {"repo": repo, "pr": pr}, actor="mcp-client")

        return mcp


def build_external_mcp_configs(
    *,
    hub_origin: str = "http://127.0.0.1:8765",
    local_only_project: bool = False,
    enable_github_readonly: bool = True,
    enable_playwright_preview: bool = True,
    enable_context7: bool = True,
    enable_serena_lsp: bool = False,
    project_path: str = "",
) -> dict[str, dict[str, Any]]:
    """Generate hardened, read-only-first external MCP server definitions respecting ADR 0002 & ADR 0004.

    - `github-mcp-server`: strictly `--read-only --lockdown-mode` with narrow toolsets.
    - `context7`: automatically omitted when `local_only_project=True` (zero external leakage).
    - `playwright`: `--headless --isolated` restricted to local hub `/preview/` origin.
    - `serena`: strictly read-only with `execute_shell_command` explicitly excluded.
    """
    servers: dict[str, dict[str, Any]] = {}

    if enable_github_readonly and not local_only_project:
        servers["github-readonly"] = {
            "command": "github-mcp-server",
            "args": [
                "stdio",
                "--read-only",
                "--lockdown-mode",
                "--toolsets=pull_requests,actions,issues,repos",
            ],
            "env_ref": "HERMES_GITHUB_READONLY_TOKEN",
            "read_only": True,
        }

    if enable_context7 and not local_only_project:
        servers["context7"] = {
            "command": "npx",
            "args": ["-y", "@upstash/context7-mcp"],
            "read_only": True,
        }

    if enable_playwright_preview:
        servers["playwright-preview"] = {
            "command": "npx",
            "args": [
                "-y",
                "@playwright/mcp",
                "--headless",
                "--isolated",
                "--allowed-origins",
                hub_origin.rstrip("/"),
            ],
            "read_only": True,
        }

    if enable_serena_lsp and project_path:
        servers["serena-lsp-readonly"] = {
            "command": "uvx",
            "args": [
                "--from",
                "git+https://github.com/oraios/serena",
                "serena",
                "start-mcp-server",
                "--project",
                project_path,
                "--read-only",
                "--excluded-tools",
                "execute_shell_command",
            ],
            "read_only": True,
        }

    return servers
