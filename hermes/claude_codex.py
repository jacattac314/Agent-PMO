"""Plan an operator-supervised Claude Code -> Codex plugin handoff.

This module never launches either model or changes settings. A plan is not
authorization or review evidence. Headless Hermes dispatch remains unchanged.
"""
from __future__ import annotations

import argparse
import json
import re
import subprocess
from pathlib import Path

from hermes.execution.policy import clean_subprocess_env

UPSTREAM = "https://github.com/openai/codex-plugin-cc"
_SHA = re.compile(r"[0-9a-f]{40}")
_OPERATIONS = ("review", "adversarial-review", "rescue")


def _git(cwd: Path, *args: str) -> str:
    proc = subprocess.run(
        ["git", "-c", "core.hooksPath=/dev/null", "-c", "core.fsmonitor=false", *args],
        cwd=cwd, env=clean_subprocess_env(), capture_output=True,
        text=True, timeout=15, check=True,
    )
    return proc.stdout.strip()


def plan_handoff(
    worktree: Path, *, base_sha: str, head_sha: str, worker: str,
    operation: str = "review", plugin_ready: bool = False,
) -> dict:
    """Return a non-executing handoff on an exact clean branch snapshot.

    Only the operator can authorize dispatch. An unavailable or unverified
    plugin always produces a blocked plan and never silently installs itself.
    """
    if operation not in _OPERATIONS:
        raise ValueError("unsupported plugin operation")
    if worker not in ("claude", "codex", "gemini", "antigravity", "agy", "local"):
        raise ValueError("unknown implementing agent")
    if worker == "codex":
        raise ValueError("Codex must not review or rescue its own work as independent verification")
    if not all(_SHA.fullmatch(s) for s in (base_sha, head_sha)):
        raise ValueError("full lowercase commit SHAs are required")
    if base_sha == head_sha:
        raise ValueError("empty review range")
    cwd = worktree.resolve(strict=True)
    root = Path(_git(cwd, "rev-parse", "--show-toplevel")).resolve()
    if root != cwd:
        raise ValueError("select the root of the authorized task worktree")
    branch = _git(cwd, "symbolic-ref", "--short", "HEAD")
    if branch in ("main", "master") or not branch.startswith("hermes/exec-"):
        raise ValueError("select an isolated Hermes execution branch")
    if not (cwd / ".git").is_file():
        raise ValueError("a linked task worktree is required")
    if _git(cwd, "rev-parse", "HEAD") != head_sha:
        raise ValueError("HEAD changed; rebuild the handoff")
    if _git(cwd, "status", "--porcelain", "--untracked-files=all"):
        raise ValueError("worktree is dirty; commit and verify the exact review snapshot first")
    _git(cwd, "merge-base", "--is-ancestor", base_sha, head_sha)

    command = (
        f"/codex:{operation} --base {base_sha} --background"
        if operation != "rescue" else
        f"/codex:rescue --fresh --background At commit {head_sha}, reproduce the operator-approved reviewed defect and make the smallest scoped fix. "
        "Do not push, merge, install software, spend, or edit outside this task worktree."
    )
    return {
        "provider": "codex-plugin-cc",
        "source": UPSTREAM,
        "status": "approval_required" if plugin_ready else "blocked",
        "reason": ("Operator must authorize the exact command against this worktree and approval scope."
                   if plugin_ready else "Plugin readiness has not been verified by the operator."),
        "worker": worker,
        "reviewer": "codex",
        "operation": operation,
        "branch": branch,
        "base_sha": base_sha,
        "head_sha": head_sha,
        "command": command if plugin_ready else None,
        "requires_write_approval": operation == "rescue",
        "requires_operator_approval": True,
        "requires_retest_and_fresh_review": operation == "rescue",
        "dispatch_executed": False,
        "review_evidence": False,
    }


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("worktree", type=Path)
    parser.add_argument("--base", required=True)
    parser.add_argument("--head", required=True)
    parser.add_argument("--worker", required=True)
    parser.add_argument("--operation", choices=_OPERATIONS, default="review")
    parser.add_argument("--plugin-ready", action="store_true",
                        help="operator has already verified readiness; not an approval or an installation")
    args = parser.parse_args(argv)
    try:
        print(json.dumps(plan_handoff(
            args.worktree, base_sha=args.base, head_sha=args.head, worker=args.worker,
            operation=args.operation, plugin_ready=args.plugin_ready,
        ), indent=2))
    except (ValueError, OSError, subprocess.SubprocessError) as exc:
        parser.exit(2, f"Handoff refused: {exc}\n")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
