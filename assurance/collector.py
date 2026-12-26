"""Build assurance evidence from independently fetched GitHub API responses."""

from __future__ import annotations

from pathlib import Path
from typing import Any

from assurance.gate import validate
from assurance.history import record


def collect(
    pr: dict[str, Any],
    runs: list[dict[str, Any]],
    files: list[dict[str, Any]],
    reviews: list[dict[str, Any]],
    workflow_id: int,
) -> dict[str, Any]:
    sha = pr["head"]["sha"]
    author = pr["user"]["login"]
    matching = [
        r
        for r in runs
        if r.get("head_sha") == sha and r.get("workflow_id") == workflow_id and r.get("event") == "push"
    ]
    latest = max(matching, key=lambda r: r["id"], default={})
    by_user: dict[str, str] = {}
    for review in sorted(reviews, key=lambda r: r["id"]):
        if review.get("commit_id") == sha and review.get("state") in ("APPROVED", "CHANGES_REQUESTED", "DISMISSED"):
            by_user[review["user"]["login"]] = review["state"]
    reviewer = next((u for u, s in by_user.items() if u != author and s == "APPROVED"), None)
    functional_prefixes = ("assurance/", "hermes/")
    arch_paths = {"docs/architecture/HERMES-SYSTEM.md", "docs/architecture.md"}
    return dict(
        sha=sha,
        ci_sha=latest.get("head_sha"),
        ci_conclusion=latest.get("conclusion") if latest.get("status") == "completed" else None,
        functional_diff_verified=any(
            f["filename"].startswith(functional_prefixes)
            and f["filename"].endswith(".py")
            and f.get("status") != "removed"
            and f.get("changes", 0) > 0
            for f in files
        ),
        architecture_updated=any(
            f["filename"] in arch_paths and f.get("status") != "removed" and f.get("changes", 0) > 0
            for f in files
        ),
        pr_open=pr.get("state") == "open",
        author=author,
        reviewer=reviewer,
        review_sha=sha if reviewer else None,
        review_result="approved" if reviewer and "CHANGES_REQUESTED" not in by_user.values() else None,
    )


def evaluate(
    path: str | Path,
    hour: str,
    evidence: dict[str, Any],
    previous_sha: str | None = None,
) -> dict[str, Any]:
    failures = validate(evidence, previous_sha)
    count, escalate = record(path, hour, not failures)
    return {
        "failures": failures,
        "consecutive_incomplete": count,
        "corrective_dispatch_required": escalate,
    }
