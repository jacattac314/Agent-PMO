"""`hermes list`, `hermes approve`, and `hermes discard` CLI commands.

Thin CLI wrappers over the shared fail-closed deferred-decision service in
`hermes.approvals.decision`.
"""

from __future__ import annotations

import json
import os
from pathlib import Path
from typing import Any

from hermes.approvals.decision import (
    DecisionError,
    approve_and_merge_task,
    discard_task_branch,
    list_pending_runs,
)
from hermes.kernel.config import load_repo_config
from hermes.kernel.worktree import git_summary


def _resolve_operator(actor: str) -> str:
    cleaned = (actor or "").strip()
    if cleaned:
        return cleaned
    return os.environ.get("HERMES_OPERATOR", "").strip() or "operator"


def _resolve_paths(
    repo: str,
    ledger_file: str | None,
    ontology_file: str | None,
) -> tuple[Path, Path, Path]:
    repo_path = Path(repo).expanduser().resolve()
    summary = git_summary(repo_path)
    if not summary.get("is_git"):
        raise DecisionError(400, f"not a git repository: {repo_path}")
    try:
        cfg = load_repo_config(repo_path)
    except (ValueError, OSError) as exc:
        raise DecisionError(400, str(exc)) from exc
    eff_ledger = ledger_file if ledger_file is not None else cfg.ledger
    eff_ontology = ontology_file if ontology_file is not None else cfg.ontology
    ledger_path = Path(eff_ledger).expanduser().resolve() if eff_ledger else (repo_path / ".hermes" / "runs.jsonl")
    ontology_path = Path(eff_ontology).expanduser().resolve() if eff_ontology else (repo_path / ".hermes" / "ontology.jsonl")
    return repo_path, ledger_path, ontology_path


def _emit_decision_error(task_id: str, exc: DecisionError, as_json: bool) -> int:
    payload: dict[str, Any] = {
        "ok": False,
        "task_id": task_id,
        "status_code": exc.status_code,
        "error": exc.detail,
    }
    if as_json:
        print(json.dumps(payload, indent=2))
    else:
        print(f"Hermes decision failed ({exc.status_code}): {exc.detail}")
    return 1


def run_list_command(
    *,
    repo: str = ".",
    ledger_file: str | None = None,
    pending: bool = False,
    limit: int = 50,
    as_json: bool = False,
) -> int:
    """List Hermes runs from the repository ledger with live branch & approval status."""
    try:
        repo_path, ledger_path, _ = _resolve_paths(repo, ledger_file, None)
        data = list_pending_runs(repo_path, ledger_path, limit=limit, pending_only=pending)
    except DecisionError as exc:
        return _emit_decision_error("", exc, as_json)

    if as_json:
        print(json.dumps(data, indent=2))
    else:
        runs = data.get("runs") or []
        heading = "Pending Hermes Runs" if pending else "Hermes Runs"
        print(f"{heading} ({data.get('count', 0)} shown / {data.get('total_count', 0)} total)")
        if not runs:
            print("  (none)")
        for rec in runs:
            tid = rec.get("task_id") or "-"
            status = rec.get("status") or rec.get("outcome") or "-"
            base_br = rec.get("base_branch") or "-"
            branch = rec.get("branch") or "-"
            vsha = str(rec.get("verified_commit") or "-")[:10]
            flag = " [ready]" if rec.get("can_approve_merge") else ""
            print(f"  {tid:<14} {status:<18} {base_br:<12} {branch:<34} {vsha}{flag}")
    return 0


def run_approve_command(
    *,
    task_id: str,
    repo: str = ".",
    ledger_file: str | None = None,
    ontology_file: str | None = None,
    actor: str = "",
    reason: str = "",
    as_json: bool = False,
) -> int:
    """Approve and merge a deferred verified task branch into its pinned base branch."""
    try:
        repo_path, ledger_path, ontology_path = _resolve_paths(repo, ledger_file, ontology_file)
        result = approve_and_merge_task(
            repo_path,
            ontology_path,
            ledger_path,
            task_id,
            actor=_resolve_operator(actor),
            reason=reason,
        )
    except DecisionError as exc:
        return _emit_decision_error(task_id, exc, as_json)

    if as_json:
        print(json.dumps(result, indent=2))
    else:
        print(
            f"Hermes Approved & Merged [{result['task_id']}] -> "
            f"{result['base_branch']} @ {str(result.get('commit_sha', ''))[:10]}"
        )
    return 0


def run_discard_command(
    *,
    task_id: str,
    repo: str = ".",
    ledger_file: str | None = None,
    ontology_file: str | None = None,
    actor: str = "",
    reason: str = "",
    as_json: bool = False,
) -> int:
    """Discard an unmerged Hermes worktree branch and record the decision."""
    try:
        repo_path, ledger_path, ontology_path = _resolve_paths(repo, ledger_file, ontology_file)
        result = discard_task_branch(
            repo_path,
            ontology_path,
            ledger_path,
            task_id,
            actor=_resolve_operator(actor),
            reason=reason,
        )
    except DecisionError as exc:
        return _emit_decision_error(task_id, exc, as_json)

    if as_json:
        print(json.dumps(result, indent=2))
    else:
        print(f"Hermes Discarded [{result['task_id']}] -> deleted {result.get('branch', '-')}")
    return 0
