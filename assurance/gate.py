"""Fail-closed hourly evidence gate; external evidence must be independently retrieved."""

from __future__ import annotations

import re
from typing import Any


def validate(record: dict[str, Any], previous_sha: str | None = None) -> list[str]:
    errors: list[str] = []
    sha = record.get("sha", "")
    if not isinstance(sha, str) or not re.fullmatch(r"[0-9a-f]{40}", sha) or sha == previous_sha:
        errors.append("missing or unchanged commit")
    if record.get("ci_sha") != sha or record.get("ci_conclusion") != "success":
        errors.append("CI not successful for exact commit")
    if not record.get("functional_diff_verified"):
        errors.append("functional diff not verified")
    if not record.get("architecture_updated"):
        errors.append("architecture not updated")
    if not record.get("pr_open"):
        errors.append("no open PR")
    author, reviewer = record.get("author"), record.get("reviewer")
    if (
        not author
        or not reviewer
        or author == reviewer
        or record.get("review_sha") != sha
        or record.get("review_result") != "approved"
    ):
        errors.append("independent review missing")
    return errors


def escalation(consecutive_incomplete: int) -> bool:
    return consecutive_incomplete >= 2
