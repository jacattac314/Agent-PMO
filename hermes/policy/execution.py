"""Pure, fail-closed execution state and evidence rules."""
from __future__ import annotations

import re


class TransitionConflict(RuntimeError):
    """An attempt no longer owns the task or its requested transition is illegal."""


def require_attempt(task, attempt: int) -> None:
    if task is None or task["status"] != "running" or task["attempt_count"] != attempt or not task["approved"]:
        raise TransitionConflict("Execution attempt no longer owns an approved running task")


def agent_family(name: str) -> str:
    value = (name or "").strip().lower()
    return "antigravity" if value in {"antigravity", "agy", "gemini"} else value


def require_verified_evidence(
    *,
    commit_sha,
    review_commit,
    worker,
    reviewer,
    changed_files,
    test_exit_code,
    test_count,
    review_approved,
    evidence_gate_passed,
    evidence_reasons,
    error,
) -> None:
    if not (
        isinstance(commit_sha, str)
        and re.fullmatch(r"[0-9a-f]{40}|[0-9a-f]{64}", commit_sha)
        and review_commit == commit_sha
        and changed_files
        and test_exit_code == 0
        and test_count > 0
        and agent_family(reviewer)
        and agent_family(reviewer) != agent_family(worker)
        and review_approved
        and evidence_gate_passed
        and not evidence_reasons
        and not error
    ):
        raise TransitionConflict(
            "Verified requires a current commit, passing executed tests and distinct reviewer evidence"
        )
