"""`hermes run` — full LOCK -> RUN -> VERIFY (anti-cheat + secrets) -> APPROVE & MERGE workflow."""

from __future__ import annotations

import datetime as dt
import json
import shlex
import uuid
from pathlib import Path
from typing import Any

from hermes.adapters.base import build_agent_argv, run_confined_subprocess
from hermes.approvals.gate import evaluate_merge_policy, request_cli_approval
from hermes.kernel.ontology import OntologyLink, OntologyObject, OntologyStore
from hermes.kernel.worktree import (
    commit_worktree_changes,
    create_task_worktree,
    git_summary,
    inspect_worktree_diff,
    merge_preflight,
    remove_task_worktree,
    run_git,
)
from hermes.policy.actions import ActionProposal, evaluate_action
from hermes.policy.engine import Decision
from hermes.policy.guardrails import check_task_authorization
from hermes.verify.checks import verify_worktree


def _append_jsonl_ledger(ledger_path: Path | None, entry: dict[str, Any]) -> None:
    if ledger_path is None:
        return
    ledger_path.parent.mkdir(parents=True, exist_ok=True)
    with ledger_path.open("a", encoding="utf-8") as fh:
        fh.write(json.dumps(entry, sort_keys=True) + "\n")


def _record_ontology(
    ontology_path: Path | None,
    *,
    repo_name: str,
    base_branch: str,
    task_id: str,
    task_title: str,
    wt_branch: str,
    base_commit: str,
    agent_name: str,
    agent_exit: int,
    sandbox_backend: str,
    verdict_status: str,
    secret_findings: int,
    problems: list[str],
    approval_id: str = "",
    approved: bool = False,
    approval_actor: str = "operator",
    approval_reason: str = "",
    commit_sha: str = "",
    merged: bool = False,
) -> None:
    if ontology_path is None:
        return
    store = OntologyStore(ontology_path)
    repo_id = f"repo:{repo_name}"
    t_id = f"task:{task_id}"
    wt_id = f"wt:{task_id}"
    run_id = f"agent-run:{task_id}"
    ver_id = f"verdict:{task_id}"
    store.put_object(OntologyObject("Repository", repo_id, {"name": repo_name, "branch": base_branch}))
    store.put_object(OntologyObject("Task", t_id, {"title": task_title, "task_id": task_id}))
    store.put_object(OntologyObject("Worktree", wt_id, {"branch": wt_branch, "base_commit": base_commit}))
    store.put_object(
        OntologyObject(
            "AgentRun",
            run_id,
            {"agent": agent_name, "exit_code": agent_exit, "sandbox_backend": sandbox_backend},
        )
    )
    store.put_object(
        OntologyObject(
            "VerificationVerdict",
            ver_id,
            {"status": verdict_status, "secret_findings": secret_findings, "problems": problems},
        )
    )
    store.put_link(OntologyLink("targets", t_id, repo_id))
    store.put_link(OntologyLink("isolates", t_id, wt_id))
    store.put_link(OntologyLink("executes_in", run_id, wt_id))
    store.put_link(OntologyLink("verifies", ver_id, run_id))
    if approval_id:
        apr_id = f"approval:{approval_id}"
        store.put_object(
            OntologyObject(
                "ApprovalAction",
                apr_id,
                {"action_type": "ApproveAndMerge", "actor": approval_actor, "approved": approved, "reason": approval_reason},
            )
        )
        store.put_link(OntologyLink("authorizes", apr_id, ver_id))
        if merged and commit_sha:
            c_id = f"commit:{commit_sha[:12]}"
            store.put_object(OntologyObject("MergedCommit", c_id, {"sha": commit_sha, "branch": base_branch}))
            store.put_link(OntologyLink("produces", apr_id, c_id))


def _merge_verified_worktree(repo: Path, base_branch: str, branch_name: str, task_id: str) -> tuple[bool, str]:
    repo_st = run_git(repo, "status", "--porcelain")
    if repo_st.returncode != 0 or repo_st.stdout.strip():
        return False, "base repository has uncommitted changes; commit or stash before merging"
    preflight = merge_preflight(repo, base_branch, branch_name)
    if not preflight.get("clean"):
        return False, f"merge conflict preflight failed: {', '.join(preflight.get('conflicts') or [])}"
    co = run_git(repo, "checkout", base_branch)
    if co.returncode != 0:
        return False, f"failed to checkout {base_branch}: {co.stderr.strip()[:200]}"
    mg = run_git(repo, "merge", "--no-ff", branch_name, "-m", f"Hermes verified merge ({task_id})")
    if mg.returncode != 0:
        run_git(repo, "merge", "--abort")
        return False, f"git merge failed: {mg.stderr.strip()[:200]}"
    if run_git(repo, "merge-base", "--is-ancestor", branch_name, base_branch).returncode != 0:
        return False, f"post-merge check failed: {base_branch} does not contain {branch_name}"
    return True, "merged"


def run_task_command(
    *,
    task: str,
    repo: str,
    checks: list[str],
    agent: str = "",
    exec_cmd: str = "",
    sandbox_mode: str | None = None,
    approve_mode: str = "prompt",
    timeout: int = 300,
    ledger_file: str | None = None,
    ontology_file: str | None = None,
    keep_worktree: bool = False,
    as_json: bool = False,
) -> int:
    """Execute one agent task inside an isolated worktree with anti-cheat verification and human approval."""
    repo_path = Path(repo).expanduser().resolve()
    summary = git_summary(repo_path)
    if not summary.get("is_git"):
        return _emit({"status": "rejected", "merged": False, "error": f"not a git repository: {repo_path}"}, as_json, 1)

    auth_err = check_task_authorization(
        repo_path=repo_path,
        title=task,
        test_command=" && ".join(checks),
        allowed_roots=[repo_path.parent, repo_path],
    )
    if auth_err:
        return _emit({"status": "denied", "merged": False, "error": auth_err}, as_json, 1)

    exec_argv = shlex.split(exec_cmd) if exec_cmd.strip() else None
    try:
        argv = build_agent_argv(agent, task, exec_argv=exec_argv)
    except ValueError as exc:
        return _emit({"status": "denied", "merged": False, "error": str(exc)}, as_json, 1)

    task_id = f"run-{uuid.uuid4().hex[:8]}"
    base_branch = summary["branch"] or "main"
    spec = create_task_worktree(repo_path, task_id, attempt_no=1)
    ledger_path = Path(ledger_file).expanduser().resolve() if ledger_file else None
    ontology_path = Path(ontology_file).expanduser().resolve() if ontology_file else None
    started_at = dt.datetime.now(dt.timezone.utc).isoformat()
    merged = False

    try:
        agent_res = run_confined_subprocess(
            argv,
            cwd=spec.worktree_dir,
            agent=agent or "exec",
            timeout=timeout,
            sandbox_mode=sandbox_mode,
        )
        changed_files, diff_stat = inspect_worktree_diff(spec)
        check_commands = [shlex.split(c) for c in checks if c.strip()]
        verification = verify_worktree(
            spec.worktree_dir,
            base_ref=spec.base_commit,
            check_commands=check_commands,
            timeout=timeout,
            sandbox_mode=sandbox_mode,
            run_secret_scan=True,
        )
        if not agent_res.ok:
            verification.passed = False
            verification.status = "rejected"
            verification.problems.insert(0, f"agent exited with code {agent_res.exit_code}")
        if not changed_files:
            verification.passed = False
            verification.status = "rejected"
            verification.problems.append("agent made no file changes")

        secret_findings = int((verification.secret_scan or {}).get("finding_count", 0))
        if not verification.passed:
            _append_jsonl_ledger(
                ledger_path,
                {
                    "task_id": task_id,
                    "repo": repo_path.name,
                    "started_at": started_at,
                    "outcome": "failed",
                    "problems": verification.problems,
                    "changed_files": changed_files,
                },
            )
            _record_ontology(
                ontology_path,
                repo_name=repo_path.name,
                base_branch=base_branch,
                task_id=task_id,
                task_title=task,
                wt_branch=spec.branch_name,
                base_commit=spec.base_commit,
                agent_name=agent_res.agent,
                agent_exit=agent_res.exit_code,
                sandbox_backend=agent_res.sandbox_backend,
                verdict_status=verification.status,
                secret_findings=secret_findings,
                problems=verification.problems,
            )
            return _emit(
                {
                    "task_id": task_id,
                    "status": "rejected",
                    "merged": False,
                    "changed_files": changed_files,
                    "diff_stat": diff_stat,
                    "agent": {"name": agent_res.agent, "exit_code": agent_res.exit_code, "sandbox": agent_res.sandbox_backend},
                    "verification": verification.to_dict(),
                },
                as_json,
                1,
            )

        commit_sha = commit_worktree_changes(spec, f"Hermes verified task {task_id}: {task[:72]}")
        decision, pol_reason = evaluate_merge_policy(project=repo_path.name, repo_path=repo_path)
        if decision == Decision.DENY:
            return _emit({"task_id": task_id, "status": "denied", "merged": False, "error": pol_reason}, as_json, 1)

        approval = request_cli_approval(mode=approve_mode, worktree_branch=spec.branch_name, diff_stat=diff_stat)
        action_dec = evaluate_action(
            ActionProposal(
                action_type="ApproveAndMerge",
                actor=approval.actor,
                target_id=f"wt:{task_id}",
                params={"verdict_status": verification.status, "secret_findings": secret_findings, "approved": approval.approved},
            )
        )
        merge_note = approval.reason if approval.approved else action_dec.reason
        if approval.approved and action_dec.allowed:
            merged, merge_note = _merge_verified_worktree(repo_path, base_branch, spec.branch_name, task_id)
            if not merged:
                return _emit({"task_id": task_id, "status": "merge_blocked", "merged": False, "error": merge_note}, as_json, 1)

        status = "merged" if merged else "verified_unmerged"
        _append_jsonl_ledger(
            ledger_path,
            {
                "task_id": task_id,
                "repo": repo_path.name,
                "started_at": started_at,
                "outcome": "verified",
                "status": status,
                "commit_sha": commit_sha,
                "approval_id": approval.approval_id,
                "changed_files": changed_files,
            },
        )
        _record_ontology(
            ontology_path,
            repo_name=repo_path.name,
            base_branch=base_branch,
            task_id=task_id,
            task_title=task,
            wt_branch=spec.branch_name,
            base_commit=spec.base_commit,
            agent_name=agent_res.agent,
            agent_exit=agent_res.exit_code,
            sandbox_backend=agent_res.sandbox_backend,
            verdict_status=verification.status,
            secret_findings=secret_findings,
            problems=verification.problems,
            approval_id=approval.approval_id,
            approved=approval.approved,
            approval_actor=approval.actor,
            approval_reason=merge_note,
            commit_sha=commit_sha,
            merged=merged,
        )
        return _emit(
            {
                "task_id": task_id,
                "status": status,
                "merged": merged,
                "commit_sha": commit_sha,
                "branch": spec.branch_name,
                "changed_files": changed_files,
                "diff_stat": diff_stat,
                "approval": {"approved": approval.approved, "id": approval.approval_id, "reason": merge_note},
                "verification": verification.to_dict(),
            },
            as_json,
            0,
        )
    finally:
        if merged or not keep_worktree:
            remove_task_worktree(spec, delete_branch=True)


def _emit(payload: dict[str, Any], as_json: bool, code: int) -> int:
    if as_json:
        print(json.dumps(payload, indent=2))
    else:
        print(f"Hermes Run [{payload.get('task_id', '-')}] -> {str(payload.get('status', '')).upper()} (merged={payload.get('merged')})")
        if payload.get("error"):
            print(f"  Error: {payload['error']}")
        if payload.get("diff_stat"):
            print(f"  Diff:\n{payload['diff_stat']}")
        ver = payload.get("verification") or {}
        for prob in ver.get("problems") or []:
            print(f"  - REJECTED: {prob}")
    return code
