"""Shared deferred-decision service for Approve & Merge and Discard (CLI + Ops Console).

Provides one audited, lock-serialized, fail-closed implementation used by both
`hermes approve` / `hermes discard` / `hermes list` and the `/ops` Console HTTP API.
"""

from __future__ import annotations

import contextlib
import datetime as dt
import json
import re
import shutil
import threading
import uuid
from collections.abc import Callable, Iterator
from pathlib import Path
from typing import Any

try:
    import fcntl
except ImportError:  # pragma: no cover - non-POSIX fallback
    fcntl = None  # type: ignore[assignment]

from hermes.approvals.gate import evaluate_merge_policy
from hermes.kernel.ontology import OntologyLink, OntologyObject, OntologyStore
from hermes.kernel.redaction import redact_structure
from hermes.kernel.worktree import git_summary, merge_preflight, run_git
from hermes.policy.actions import ActionProposal, evaluate_action
from hermes.policy.engine import Decision

_TASK_ID_RE = re.compile(r"[A-Za-z0-9._-]{1,100}")
_COMMIT_SHA_RE = re.compile(r"[0-9a-fA-F]{40,64}")
_PROCESS_LOCK = threading.Lock()


class DecisionError(RuntimeError):
    """Structured fail-closed decision error carrying an HTTP-aligned status code."""

    def __init__(self, status_code: int, detail: str) -> None:
        super().__init__(detail)
        self.status_code = int(status_code)
        self.detail = str(detail)


def _slugify_source(source_label: str) -> str:
    return re.sub(r"[^a-z0-9]+", "-", (source_label or "").strip().lower()).strip("-") or "cli"


def _cleanup_linked_branch_worktrees(target_repo: Path, branch: str) -> None:
    """Remove any linked git worktree checked out on `refs/heads/<branch>` before branch deletion."""
    proc = run_git(target_repo, "worktree", "list", "--porcelain")
    if proc.returncode != 0:
        return
    repo_resolved = target_repo.resolve()
    want_ref = f"refs/heads/{branch}"
    cur_wt: Path | None = None
    to_remove: list[Path] = []
    for line in proc.stdout.splitlines() + [""]:
        if line.startswith("worktree "):
            cur_wt = Path(line.split(" ", 1)[1].strip()).resolve()
        elif line.startswith("branch ") and cur_wt is not None:
            if line.split(" ", 1)[1].strip() == want_ref and cur_wt != repo_resolved:
                to_remove.append(cur_wt)
        elif not line.strip():
            cur_wt = None
    for wt in to_remove:
        run_git(target_repo, "worktree", "remove", "--force", str(wt))
        if wt.exists():
            shutil.rmtree(wt, ignore_errors=True)
    if to_remove:
        run_git(target_repo, "worktree", "prune")


@contextlib.contextmanager
def _decision_lock(ontology_path: Path) -> Iterator[None]:
    """Serialize decisions across both threads (in-process) and processes (CLI vs Hub)."""
    lock_file = ontology_path.parent / f".{ontology_path.name}.decision.lock"
    with _PROCESS_LOCK:
        lock_file.parent.mkdir(parents=True, exist_ok=True)
        with lock_file.open("a+", encoding="utf-8") as fh:
            if fcntl is not None:
                fcntl.flock(fh.fileno(), fcntl.LOCK_EX)
            try:
                yield
            finally:
                if fcntl is not None:
                    fcntl.flock(fh.fileno(), fcntl.LOCK_UN)


def append_run_ledger(ledger_path: Path, entry: dict[str, Any]) -> None:
    """Append one redacted JSONL run ledger entry under an exclusive file lock."""
    ledger_path.parent.mkdir(parents=True, exist_ok=True)
    line = json.dumps(redact_structure(entry, strip_sensitive_keys=True), sort_keys=True) + "\n"
    with ledger_path.open("a", encoding="utf-8") as fh:
        if fcntl is not None:
            fcntl.flock(fh.fileno(), fcntl.LOCK_EX)
        try:
            fh.write(line)
            fh.flush()
        finally:
            if fcntl is not None:
                fcntl.flock(fh.fileno(), fcntl.LOCK_UN)


def list_live_hermes_branches(target_repo: Path | None) -> dict[str, str]:
    """Return `{branch_name: tip_sha}` for all local `refs/heads/hermes/*` branches."""
    if target_repo is None or not target_repo.is_dir():
        return {}
    proc = run_git(target_repo, "for-each-ref", "--format=%(refname:short)\t%(objectname)", "refs/heads/hermes/")
    if proc.returncode != 0:
        return {}
    out: dict[str, str] = {}
    for line in proc.stdout.splitlines():
        if "\t" in line:
            name, sha = line.split("\t", 1)
            if name.strip() and sha.strip():
                out[name.strip()] = sha.strip()
    return out


def list_pending_runs(
    repo_path: Path | None,
    ledger_path: Path,
    *,
    limit: int = 50,
    pending_only: bool = False,
) -> dict[str, Any]:
    """Read runs from `ledger_path` and annotate live branch & pinned-commit eligibility."""
    if limit < 1:
        raise DecisionError(400, "limit must be a positive integer (>= 1)")
    all_runs: list[dict[str, Any]] = []
    if ledger_path.is_file():
        try:
            lines = ledger_path.read_text(encoding="utf-8").splitlines()
        except OSError as exc:
            raise DecisionError(503, f"run ledger unavailable: {exc}") from exc
        for line in lines:
            if line.strip():
                try:
                    rec = json.loads(line)
                except json.JSONDecodeError:
                    continue
                if isinstance(rec, dict):
                    all_runs.append(rec)

    total_count = len(all_runs)
    latest_status: dict[str, str] = {}
    for rec in all_runs:
        tid = rec.get("task_id")
        if isinstance(tid, str) and tid:
            latest_status[tid] = str(rec.get("status") or rec.get("outcome") or "")

    live_branches = list_live_hermes_branches(repo_path)
    annotated: list[dict[str, Any]] = []
    seen_pending: set[str] = set()
    for rec in reversed(all_runs[-limit:] if not pending_only else all_runs):
        item = dict(rec)
        branch = str(item.get("branch") or "")
        tid = str(item.get("task_id") or "")
        verified_commit = str(item.get("verified_commit") or "").strip()
        tip_sha = live_branches.get(branch, "")
        avail = bool(tip_sha)
        tip_matches = bool(verified_commit and tip_sha == verified_commit)
        cur_st = latest_status.get(tid, str(item.get("status") or ""))
        can_merge = bool(avail and tip_matches and cur_st in ("verified_unmerged", "merge_blocked"))
        item["branch_available"] = avail
        item["branch_tip_matches_verified"] = tip_matches
        item["can_approve_merge"] = can_merge
        if pending_only:
            if not can_merge or tid in seen_pending:
                continue
            seen_pending.add(tid)
        annotated.append(item)
        if pending_only and len(annotated) >= limit:
            break

    return {"runs": annotated, "count": len(annotated), "total_count": total_count}


def _resolve_target_repo(
    repo_path: Path | None,
    repo_name: str,
    repo_resolver: Callable[[str | None], Path] | None,
) -> Path:
    if repo_resolver is not None:
        return repo_resolver(repo_name or None)
    if repo_path is not None and repo_path.is_dir():
        return repo_path.expanduser().resolve()
    raise DecisionError(400, "target repository not configured")


def approve_and_merge_task(
    repo_path: Path | None,
    ontology_path: Path,
    ledger_path: Path,
    task_id: str,
    *,
    actor: str = "operator",
    reason: str = "",
    source_label: str = "CLI",
    repo_resolver: Callable[[str | None], Path] | None = None,
) -> dict[str, Any]:
    """Approve and `--no-ff` merge a verified deferred commit SHA onto its recorded base branch."""
    if not _TASK_ID_RE.fullmatch(task_id or ""):
        raise DecisionError(400, "invalid task_id format")

    with _decision_lock(ontology_path):
        ont = OntologyStore(ontology_path)
        wt_obj = ont.get_object(f"wt:{task_id}")
        verdict_obj = ont.get_object(f"verdict:{task_id}")
        if wt_obj is None or verdict_obj is None:
            raise DecisionError(404, f"verified worktree/verdict not found for '{task_id}'")
        v_props = verdict_obj.get("properties") or {}
        wt_props = wt_obj.get("properties") or {}
        branch = str(wt_props.get("branch") or "").strip()
        if not branch.startswith("hermes/") or ".." in branch or branch.startswith("-"):
            raise DecisionError(403, "refusing to merge non-hermes branch")

        decision = evaluate_action(
            ActionProposal(
                action_type="ApproveAndMerge",
                actor=actor,
                target_id=f"wt:{task_id}",
                params={
                    "verdict_status": v_props.get("status"),
                    "secret_findings": v_props.get("secret_findings"),
                    "approved": True,
                },
            )
        )
        if not decision.allowed:
            raise DecisionError(403, decision.reason)

        verified_commit = str(v_props.get("verified_commit") or wt_props.get("verified_commit") or "").strip()
        if not _COMMIT_SHA_RE.fullmatch(verified_commit):
            raise DecisionError(409, "run does not record a pinned verified commit SHA; re-verify before merging")
        eff_base_branch = str(wt_props.get("base_branch") or "").strip()
        if not eff_base_branch or eff_base_branch == "HEAD" or ".." in eff_base_branch or eff_base_branch.startswith("-"):
            raise DecisionError(409, "run does not record a valid per-run target branch (base_branch); cannot merge safely")

        repo_name = ""
        try:
            graph = ont.lineage(f"task:{task_id}")
            for obj in graph.get("objects", []):
                if obj.get("object_type") == "MergedCommit":
                    raise DecisionError(409, f"run '{task_id}' has already been merged")
                if obj.get("object_type") == "Repository":
                    repo_name = str((obj.get("properties") or {}).get("name") or "")
        except KeyError:
            pass

        target_repo = _resolve_target_repo(repo_path, repo_name, repo_resolver)
        pol_decision, pol_reason = evaluate_merge_policy(project=target_repo.name, repo_path=target_repo, actor=actor)
        if pol_decision == Decision.DENY:
            raise DecisionError(403, pol_reason)

        if run_git(target_repo, "rev-parse", "--verify", f"refs/heads/{eff_base_branch}").returncode != 0:
            raise DecisionError(409, f"recorded target branch '{eff_base_branch}' does not exist locally")

        tip_proc = run_git(target_repo, "rev-parse", "--verify", f"refs/heads/{branch}")
        if tip_proc.returncode != 0:
            raise DecisionError(404, f"verified branch '{branch}' does not exist locally")
        tip_sha = tip_proc.stdout.strip()
        if tip_sha != verified_commit:
            raise DecisionError(
                409,
                f"branch '{branch}' tip ({tip_sha[:12]}) no longer matches verified commit "
                f"({verified_commit[:12]}); refusing to merge unverified commits",
            )
        if run_git(target_repo, "rev-parse", "--verify", f"{verified_commit}^{{commit}}").returncode != 0:
            raise DecisionError(409, f"verified commit '{verified_commit[:12]}' not found in repository")

        summary = git_summary(target_repo)
        current_branch = str(summary.get("branch") or "")
        if not current_branch or current_branch == "HEAD":
            raise DecisionError(409, f"base repository is in detached HEAD state; checkout '{eff_base_branch}' before merging")
        if current_branch != eff_base_branch:
            raise DecisionError(
                409,
                f"repository is currently on '{current_branch}', but this run targets '{eff_base_branch}'; "
                f"checkout '{eff_base_branch}' before approving",
            )
        st_proc = run_git(target_repo, "status", "--porcelain")
        if st_proc.returncode != 0 or st_proc.stdout.strip():
            raise DecisionError(409, "base repository has uncommitted changes; commit or stash before merging")

        preflight = merge_preflight(target_repo, eff_base_branch, verified_commit)
        if not preflight.get("clean"):
            conflicts = ", ".join(preflight.get("conflicts") or [])
            raise DecisionError(409, f"merge conflict preflight failed: {conflicts}")

        mg = run_git(target_repo, "merge", "--no-ff", verified_commit, "-m", f"Hermes verified merge ({task_id})")
        if mg.returncode != 0:
            run_git(target_repo, "merge", "--abort")
            raise DecisionError(409, f"git merge failed: {mg.stderr.strip()[:200]}")
        if run_git(target_repo, "merge-base", "--is-ancestor", verified_commit, eff_base_branch).returncode != 0:
            raise DecisionError(500, f"post-merge check failed: {eff_base_branch} does not contain verified commit {verified_commit[:12]}")

        head_sha = run_git(target_repo, "rev-parse", "HEAD").stdout.strip()
        _cleanup_linked_branch_worktrees(target_repo, branch)
        run_git(target_repo, "update-ref", "-d", f"refs/heads/{branch}", verified_commit)

        apr_reason = reason.strip() or f"approved via {source_label}"
        apr_id = f"approval:{_slugify_source(source_label)}-{uuid.uuid4().hex[:8]}"
        ont.put_object(OntologyObject("ApprovalAction", apr_id, {
            "action_type": "ApproveAndMerge", "actor": actor, "approved": True,
            "verified_commit": verified_commit, "base_branch": eff_base_branch, "reason": apr_reason,
        }))
        ont.put_link(OntologyLink("authorizes", apr_id, f"verdict:{task_id}"))
        commit_oid = f"commit:{head_sha[:12]}"
        ont.put_object(OntologyObject("MergedCommit", commit_oid, {
            "commit_sha": head_sha, "verified_commit": verified_commit, "branch": eff_base_branch, "merged": True,
        }))
        ont.put_link(OntologyLink("produces", apr_id, commit_oid))
        append_run_ledger(ledger_path, {
            "task_id": task_id, "repo": target_repo.name, "base_branch": eff_base_branch,
            "started_at": dt.datetime.now(dt.timezone.utc).isoformat(), "outcome": "verified", "status": "merged",
            "commit_sha": head_sha, "verified_commit": verified_commit, "branch": branch,
            "branch_preserved": False, "approval_id": apr_id, "actor": actor,
        })
        return {
            "ok": True, "task_id": task_id, "repo": target_repo.name, "status": "merged",
            "base_branch": eff_base_branch, "verified_commit": verified_commit,
            "commit_sha": head_sha, "branch": branch, "approval_id": apr_id, "actor": actor,
        }


def discard_task_branch(
    repo_path: Path | None,
    ontology_path: Path,
    ledger_path: Path,
    task_id: str,
    *,
    actor: str = "operator",
    reason: str = "",
    source_label: str = "CLI",
    repo_resolver: Callable[[str | None], Path] | None = None,
) -> dict[str, Any]:
    """Delete an unmerged `hermes/*` branch and record a governed DiscardWorktree action."""
    if not _TASK_ID_RE.fullmatch(task_id or ""):
        raise DecisionError(400, "invalid task_id format")
    decision = evaluate_action(ActionProposal("DiscardWorktree", actor=actor, target_id=f"wt:{task_id}", params={}))
    if not decision.allowed:
        raise DecisionError(403, decision.reason)

    with _decision_lock(ontology_path):
        ont = OntologyStore(ontology_path)
        wt_obj = ont.get_object(f"wt:{task_id}")
        if wt_obj is None:
            raise DecisionError(404, f"worktree not found for '{task_id}'")
        branch = str((wt_obj.get("properties") or {}).get("branch") or "").strip()
        if not branch.startswith("hermes/") or ".." in branch or branch.startswith("-"):
            raise DecisionError(403, "refusing to discard non-hermes branch")

        repo_name = ""
        try:
            for obj in ont.lineage(f"task:{task_id}").get("objects", []):
                if obj.get("object_type") == "MergedCommit":
                    raise DecisionError(409, f"run '{task_id}' is already merged and cannot be discarded")
                if obj.get("object_type") == "Repository":
                    repo_name = str((obj.get("properties") or {}).get("name") or "")
        except KeyError:
            pass

        target_repo = _resolve_target_repo(repo_path, repo_name, repo_resolver)
        if run_git(target_repo, "rev-parse", "--verify", f"refs/heads/{branch}").returncode != 0:
            raise DecisionError(404, f"branch '{branch}' does not exist locally (already discarded or merged)")
        _cleanup_linked_branch_worktrees(target_repo, branch)
        del_res = run_git(target_repo, "branch", "-D", branch)
        if del_res.returncode != 0:
            raise DecisionError(409, f"failed to delete branch {branch}: {del_res.stderr.strip()[:200]}")

        apr_reason = reason.strip() or f"discarded via {source_label}"
        apr_id = f"approval:discard-{uuid.uuid4().hex[:8]}"
        ont.put_object(OntologyObject("ApprovalAction", apr_id, {
            "action_type": "DiscardWorktree", "actor": actor, "approved": False, "reason": apr_reason,
        }))
        if ont.get_object(f"verdict:{task_id}") is not None:
            ont.put_link(OntologyLink("authorizes", apr_id, f"verdict:{task_id}"))
        append_run_ledger(ledger_path, {
            "task_id": task_id, "repo": target_repo.name,
            "started_at": dt.datetime.now(dt.timezone.utc).isoformat(), "outcome": "discarded",
            "status": "discarded", "branch": branch, "branch_preserved": False, "approval_id": apr_id, "actor": actor,
        })
        return {
            "ok": True, "task_id": task_id, "repo": target_repo.name, "status": "discarded",
            "branch": branch, "deleted": True, "approval_id": apr_id, "actor": actor,
        }
