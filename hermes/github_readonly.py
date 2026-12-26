"""Strictly read-only GitHub PR & CI check reader (docs/tooling.md Priority 1 first useful slice)."""

from __future__ import annotations

import json
import os
import urllib.request
from typing import Any, Callable

from hermes.redaction import redact_text


class GitHubReadOnlyClient:
    """Read-only GitHub PR check inspector restricted to an explicit repo allowlist and GET requests only."""

    API_BASE = "https://api.github.com"

    def __init__(
        self,
        *,
        allowed_repos: set[str],
        token: str | None = None,
        http_get: Callable[[str, dict[str, str], int], tuple[int, str]] | None = None,
    ) -> None:
        self.allowed_repos = {r.strip().lower() for r in allowed_repos if r.strip()}
        self._token = (token if token is not None else os.environ.get("HERMES_GITHUB_READONLY_TOKEN", "")).strip()
        self.http_get = http_get or self._default_http_get

    @staticmethod
    def _default_http_get(url: str, headers: dict[str, str], timeout: int) -> tuple[int, str]:
        req = urllib.request.Request(url, headers=headers, method="GET")
        with urllib.request.urlopen(req, timeout=timeout) as resp:
            return int(resp.status), resp.read().decode("utf-8", errors="replace")

    def _validate_repo(self, repo: str) -> str:
        norm = (repo or "").strip().lower()
        if "/" not in norm or norm not in self.allowed_repos:
            raise PermissionError(f"Repository '{repo}' is not in ALLOWED_GITHUB_REPOS")
        return repo.strip()

    def _get_json(self, path: str, *, method: str = "GET", timeout: int = 10) -> Any:
        if method.upper() != "GET":
            raise PermissionError("GitHubReadOnlyClient refuses all write methods (read-only boundary)")
        headers = {
            "Accept": "application/vnd.github+json",
            "User-Agent": "Hermes-PMO-ReadOnly/2.1",
        }
        if self._token:
            headers["Authorization"] = f"Bearer {self._token}"
        status, body = self.http_get(f"{self.API_BASE}{path}", headers, timeout)
        if status < 200 or status >= 300:
            raise RuntimeError(f"GitHub read failed with HTTP {status}: {redact_text(body[:200])}")
        return json.loads(body)

    def get_pr_check_summary(self, repo: str, pr_number: int) -> dict[str, Any]:
        """Answer 'What failed on this PR?' with exact check names, conclusions, and direct source links."""
        clean_repo = self._validate_repo(repo)
        if pr_number <= 0:
            raise ValueError("pr_number must be positive")

        pr = self._get_json(f"/repos/{clean_repo}/pulls/{pr_number}")
        head_sha = str(pr.get("head", {}).get("sha", ""))
        if not head_sha:
            raise RuntimeError("PR response missing head SHA")

        checks_resp = self._get_json(f"/repos/{clean_repo}/commits/{head_sha}/check-runs")
        runs = checks_resp.get("check_runs", []) if isinstance(checks_resp, dict) else []

        failed_checks: list[dict[str, Any]] = []
        passed_checks: list[dict[str, Any]] = []
        pending_checks: list[dict[str, Any]] = []
        for run in runs:
            entry = {
                "name": str(run.get("name", "")),
                "status": str(run.get("status", "")),
                "conclusion": run.get("conclusion"),
                "url": str(run.get("details_url") or run.get("html_url") or ""),
            }
            if entry["status"] != "completed":
                pending_checks.append(entry)
            elif entry["conclusion"] in ("success", "neutral", "skipped"):
                passed_checks.append(entry)
            else:
                failed_checks.append(entry)

        if failed_checks:
            headline = f"PR #{pr_number} ({clean_repo}): {len(failed_checks)} check(s) failed — " + ", ".join(
                f"{c['name']} ({c['conclusion']})" for c in failed_checks
            )
            overall = "failed"
        elif pending_checks:
            headline = f"PR #{pr_number} ({clean_repo}): {len(pending_checks)} check(s) still running"
            overall = "pending"
        elif passed_checks:
            headline = f"PR #{pr_number} ({clean_repo}): all {len(passed_checks)} check(s) passed"
            overall = "passed"
        else:
            headline = f"PR #{pr_number} ({clean_repo}): no CI check runs reported for {head_sha[:8]}"
            overall = "no_checks"

        return {
            "read_only": True,
            "repo": clean_repo,
            "pr_number": pr_number,
            "title": redact_text(str(pr.get("title", ""))),
            "pr_url": str(pr.get("html_url", "")),
            "head_sha": head_sha,
            "overall": overall,
            "summary": headline,
            "failed_checks": failed_checks,
            "passed_checks": passed_checks,
            "pending_checks": pending_checks,
        }
