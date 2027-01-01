"""`hermes run` — full LOCK -> RUN -> VERIFY (anti-cheat + secrets) -> APPROVE & MERGE workflow."""

from __future__ import annotations

import datetime as dt
import json
import shlex
import uuid
from pathlib import Path
from typing import Any

from hermes.adapters.base import build_agent_argv, run_confined_subprocess
from hermes.approvals.decision import append_run_ledger
from hermes.approvals.gate import evaluate_merge_policy, request_cli_approval
from hermes.kernel.config import load_repo_config
from hermes.kernel.ontology import record_run_lineage
from hermes.kernel.packet import build_task_packet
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

MAX_ALLOWED_RETRIES = 3


def _append_jsonl_ledger(ledger_path: Path | None, entry: dict[str, Any]) -> str | None:
    if ledger_path is None:
        return None
    try:
        append_run_ledger(ledger_path, entry)
        return None
    except OSError as exc:
        return f"ledger write failed: {exc}"


def _safe_record_lineage(ontology_path: Path | None, **kwargs: Any) -> str | None:
    try:
        record_run_lineage(ontology_path, **kwargs)
        return None
    except Exception as exc:
        return f"ontology write failed: {exc}"


def _merge_verified_worktree(repo: Path, base_branch: str, branch_name: str, task_id: str) -> tuple[bool, str, str]:
    if not base_branch or base_branch == "HEAD":
        return False, "base repository is in detached HEAD state; checkout a branch before merging", ""
    repo_st = run_git(repo, "status", "--porcelain")
    if repo_st.returncode != 0 or repo_st.stdout.strip():
        return False, "base repository has uncommitted changes; commit or stash before merging", ""
    preflight = merge_preflight(repo, base_branch, branch_name)
    if not preflight.get("clean"):
        return False, f"merge conflict preflight failed: {', '.join(preflight.get('conflicts') or [])}", ""
    co = run_git(repo, "checkout", base_branch)
    if co.returncode != 0:
        return False, f"failed to checkout {base_branch}: {co.stderr.strip()[:200]}", ""
    mg = run_git(repo, "merge", "--no-ff", branch_name, "-m", f"Hermes verified merge ({task_id})")
    if mg.returncode != 0:
        run_git(repo, "merge", "--abort")
        return False, f"git merge failed: {mg.stderr.strip()[:200]}", ""
    if run_git(repo, "merge-base", "--is-ancestor", branch_name, base_branch).returncode != 0:
        return False, f"post-merge check failed: {base_branch} does not contain {branch_name}", ""
    head_sha = run_git(repo, "rev-parse", "HEAD").stdout.strip()
    return True, "merged", head_sha


def _first_error_line(text: str) -> str:
    for line in (text or "").splitlines():
        cleaned = line.strip()
        if cleaned:
            return cleaned[:240]
    return ""


def _is_non_retryable_rejection(verification: Any) -> bool:
    """Never auto-retry anti-cheat test-weakening or secret leakage."""
    secret_scan = verification.secret_scan or {}
    if int(secret_scan.get("finding_count", 0)) > 0 or not secret_scan.get("passed", True):
        return True
    if any(not chk.get("passed", True) for chk in (verification.original_test_checks or [])):
        return True
    for prob in verification.problems or []:
        low = str(prob).lower()
        if "original tests" in low or "secret scan" in low:
            return True
    return False


def _collect_failure_output(verification: Any, agent_stderr: str) -> str:
    parts: list[str] = []
    if verification.problems:
        parts.append("Problems:\n" + "\n".join(f"- {p}" for p in verification.problems))
    for chk in verification.checks or []:
        if not chk.get("passed", True):
            out = str(chk.get("output") or "").strip()
            parts.append(f"Failed check `{chk.get('command', '')}` (exit {chk.get('exit_code')}):\n{out}")
    if agent_stderr.strip():
        parts.append(f"Agent stderr:\n{agent_stderr.strip()}")
    return "\n\n".join(parts)


def run_task_command(
    *,
    task: str,
    repo: str,
    checks: list[str] | None,
    agent: str = "",
    exec_cmd: str = "",
    sandbox_mode: str | None = None,
    approve_mode: str | None = None,
    timeout: int | None = None,
    ledger_file: str | None = None,
    ontology_file: str | None = None,
    keep_worktree: bool = False,
    max_retries: int = 0,
    as_json: bool = False,
) -> int:
    """Execute one agent task inside an isolated worktree with anti-cheat verification and human approval."""
    repo_path = Path(repo).expanduser().resolve()
    summary = git_summary(repo_path)
    if not summary.get("is_git"):
        return _emit({"status": "rejected", "merged": False, "error": f"not a git repository: {repo_path}"}, as_json, 1)

    if max_retries < 0 or max_retries > MAX_ALLOWED_RETRIES:
        return _emit(
            {"status": "denied", "merged": False, "error": f"max-retries must be between 0 and {MAX_ALLOWED_RETRIES}"},
            as_json,
            1,
        )

    try:
        cfg = load_repo_config(repo_path)
    except (ValueError, OSError) as exc:
        return _emit({"status": "denied", "merged": False, "error": str(exc)}, as_json, 1)

    eff_checks = list(checks) if checks else list(cfg.checks)
    if not eff_checks:
        return _emit(
            {"status": "denied", "merged": False, "error": "no verification checks provided; pass --check or run `hermes init`"},
            as_json,
            1,
        )
    eff_agent = agent or ("" if exec_cmd.strip() else cfg.agent)
    eff_sandbox = sandbox_mode if sandbox_mode is not None else cfg.sandbox
    eff_approve = approve_mode if approve_mode is not None else (cfg.approve or "prompt")
    eff_timeout = timeout if timeout is not None else (cfg.timeout or 300)
    if eff_timeout < 1:
        return _emit({"status": "denied", "merged": False, "error": "timeout must be a positive integer (>= 1)"}, as_json, 1)
    eff_ledger = ledger_file if ledger_file is not None else cfg.ledger
    eff_ontology = ontology_file if ontology_file is not None else cfg.ontology

    auth_err = check_task_authorization(
        repo_path=repo_path,
        title=task,
        test_command=" && ".join(eff_checks),
        allowed_roots=[repo_path.parent, repo_path],
    )
    if auth_err:
        return _emit({"status": "denied", "merged": False, "error": auth_err}, as_json, 1)

    try:
        exec_argv = shlex.split(exec_cmd) if exec_cmd.strip() else None
        check_commands = [shlex.split(c) for c in eff_checks if c.strip()]
        if not check_commands:
            raise ValueError("no non-empty verification checks provided")
        argv = build_agent_argv(eff_agent, task, exec_argv=exec_argv)
    except ValueError as exc:
        return _emit({"status": "denied", "merged": False, "error": str(exc)}, as_json, 1)

    task_id = f"run-{uuid.uuid4().hex[:8]}"
    base_branch = summary["branch"] or "HEAD"
    ledger_path = Path(eff_ledger).expanduser().resolve() if eff_ledger else None
    ontology_path = Path(eff_ontology).expanduser().resolve() if eff_ontology else None
    started_at = dt.datetime.now(dt.timezone.utc).isoformat()
    merged = False
    preserve_branch = False
    warnings: list[str] = []
    spec = None
    attempts = 0
    max_attempts = 1 + int(max_retries)
    current_argv = list(argv)

    try:
        for attempt_no in range(1, max_attempts + 1):
            attempts = attempt_no
            try:
                spec = create_task_worktree(repo_path, task_id, attempt_no=attempt_no)
            except Exception as exc:
                return _emit(
                    {"task_id": task_id, "status": "rejected", "merged": False, "attempts": attempts,
                     "error": f"worktree creation failed: {exc}"},
                    as_json,
                    1,
                )
            agent_res = run_confined_subprocess(
                current_argv,
                cwd=spec.worktree_dir,
                agent=eff_agent or "exec",
                timeout=eff_timeout,
                sandbox_mode=eff_sandbox,
            )
            changed_files, diff_stat = inspect_worktree_diff(spec)
            verification = verify_worktree(
                spec.worktree_dir,
                base_ref=spec.base_commit,
                check_commands=check_commands,
                timeout=eff_timeout,
                sandbox_mode=eff_sandbox,
                run_secret_scan=True,
            )
            if not agent_res.ok:
                verification.passed = False
                verification.status = "rejected"
                err_detail = _first_error_line(agent_res.stderr)
                msg = f"agent exited with code {agent_res.exit_code}"
                if err_detail:
                    msg = f"{msg}: {err_detail}"
                verification.problems.insert(0, msg)
            if not changed_files:
                verification.passed = False
                verification.status = "rejected"
                verification.problems.append("agent made no file changes")

            if verification.passed:
                break
            if attempt_no >= max_attempts or _is_non_retryable_rejection(verification):
                break
            failure_text = _collect_failure_output(verification, agent_res.stderr)
            if exec_argv is None:
                pkt = build_task_packet(
                    repo_path=repo_path,
                    goal=task,
                    checks=eff_checks,
                    base_ref=spec.base_commit,
                    diff_stat=diff_stat,
                    failure_output=failure_text,
                )
                current_argv = build_agent_argv(eff_agent, f"{task}\n\n{pkt['markdown']}", exec_argv=None)
            remove_task_worktree(spec, delete_branch=True)
            spec = None

        assert spec is not None
        secret_findings = int((verification.secret_scan or {}).get("finding_count", 0))
        if not verification.passed:
            for w in (
                _append_jsonl_ledger(
                    ledger_path,
                    {"task_id": task_id, "repo": repo_path.name, "started_at": started_at, "outcome": "failed",
                     "attempts": attempts, "problems": verification.problems, "changed_files": changed_files},
                ),
                _safe_record_lineage(
                    ontology_path, repo_name=repo_path.name, base_branch=base_branch, task_id=task_id, task_title=task,
                    wt_branch=spec.branch_name, base_commit=spec.base_commit, agent_name=agent_res.agent,
                    agent_exit=agent_res.exit_code, sandbox_backend=agent_res.sandbox_backend,
                    verdict_status=verification.status, secret_findings=secret_findings, problems=verification.problems,
                ),
            ):
                if w:
                    warnings.append(w)
            payload_rej: dict[str, Any] = {
                "task_id": task_id,
                "status": "rejected",
                "merged": False,
                "attempts": attempts,
                "branch_preserved": keep_worktree,
                "changed_files": changed_files,
                "diff_stat": diff_stat,
                "agent": {"name": agent_res.agent, "exit_code": agent_res.exit_code,
                          "sandbox": agent_res.sandbox_backend, "stderr": agent_res.stderr},
                "verification": verification.to_dict(),
            }
            if warnings:
                payload_rej["warnings"] = warnings
            return _emit(payload_rej, as_json, 1)

        try:
            verified_commit_sha = commit_worktree_changes(spec, f"Hermes verified task {task_id}: {task[:72]}")
            commit_sha = verified_commit_sha
        except Exception as exc:
            preserve_branch = True
            return _emit({"task_id": task_id, "status": "rejected", "merged": False,
                          "branch_preserved": True, "error": f"commit failed: {exc}"}, as_json, 1)

        decision, pol_reason = evaluate_merge_policy(project=repo_path.name, repo_path=repo_path)
        if decision == Decision.DENY:
            for w in (
                _append_jsonl_ledger(
                    ledger_path,
                    {"task_id": task_id, "repo": repo_path.name, "base_branch": base_branch, "started_at": started_at,
                     "outcome": "denied", "status": "denied", "commit_sha": commit_sha,
                     "verified_commit": verified_commit_sha, "error": pol_reason, "changed_files": changed_files},
                ),
                _safe_record_lineage(
                    ontology_path, repo_name=repo_path.name, base_branch=base_branch, task_id=task_id, task_title=task,
                    wt_branch=spec.branch_name, base_commit=spec.base_commit, agent_name=agent_res.agent,
                    agent_exit=agent_res.exit_code, sandbox_backend=agent_res.sandbox_backend,
                    verdict_status=verification.status, secret_findings=secret_findings, problems=verification.problems,
                    approval_id=f"policy-deny-{task_id}", approved=False, approval_actor="policy",
                    approval_reason=pol_reason, commit_sha=commit_sha, verified_commit=verified_commit_sha, merged=False,
                ),
            ):
                if w:
                    warnings.append(w)
            payload_den: dict[str, Any] = {
                "task_id": task_id, "status": "denied", "merged": False, "attempts": attempts, "error": pol_reason,
            }
            if warnings:
                payload_den["warnings"] = warnings
            return _emit(payload_den, as_json, 1)

        approval = request_cli_approval(mode=eff_approve, worktree_branch=spec.branch_name, diff_stat=diff_stat)
        action_dec = evaluate_action(
            ActionProposal(
                action_type="ApproveAndMerge", actor=approval.actor, target_id=f"wt:{task_id}",
                params={"verdict_status": verification.status, "secret_findings": secret_findings, "approved": approval.approved},
            )
        )
        merge_note = approval.reason if approval.approved else action_dec.reason
        status, exit_code = "verified_unmerged", 0
        if approval.approved and action_dec.allowed:
            merged, merge_note, merged_sha = _merge_verified_worktree(repo_path, base_branch, spec.branch_name, task_id)
            if merged:
                commit_sha, status = merged_sha or commit_sha, "merged"
            else:
                preserve_branch, status, exit_code = True, "merge_blocked", 1
        else:
            # Keep the verified commit branch intact so the operator can inspect and approve/merge or discard later.
            preserve_branch = True

        branch_preserved = (not merged) and (preserve_branch or keep_worktree)
        for w in (
            _append_jsonl_ledger(
                ledger_path,
                {"task_id": task_id, "repo": repo_path.name, "base_branch": base_branch, "started_at": started_at,
                 "outcome": "verified", "status": status, "attempts": attempts, "commit_sha": commit_sha,
                 "verified_commit": verified_commit_sha, "branch": spec.branch_name,
                 "branch_preserved": branch_preserved, "approval_id": approval.approval_id,
                 "changed_files": changed_files},
            ),
            _safe_record_lineage(
                ontology_path, repo_name=repo_path.name, base_branch=base_branch, task_id=task_id, task_title=task,
                wt_branch=spec.branch_name, base_commit=spec.base_commit, agent_name=agent_res.agent,
                agent_exit=agent_res.exit_code, sandbox_backend=agent_res.sandbox_backend,
                verdict_status=verification.status, secret_findings=secret_findings, problems=verification.problems,
                approval_id=approval.approval_id, approved=approval.approved, approval_actor=approval.actor,
                approval_reason=merge_note, commit_sha=commit_sha, verified_commit=verified_commit_sha, merged=merged,
            ),
        ):
            if w:
                warnings.append(w)

        payload: dict[str, Any] = {
            "task_id": task_id, "status": status, "merged": merged, "attempts": attempts,
            "branch_preserved": branch_preserved, "base_branch": base_branch,
            "commit_sha": commit_sha, "verified_commit": verified_commit_sha, "branch": spec.branch_name,
            "changed_files": changed_files, "diff_stat": diff_stat,
            "approval": {"approved": approval.approved, "id": approval.approval_id, "reason": merge_note},
            "verification": verification.to_dict(),
        }
        if status == "merge_blocked":
            payload["error"] = merge_note
        if warnings:
            payload["warnings"] = warnings
        return _emit(payload, as_json, exit_code)
    finally:
        if spec is not None and (merged or not keep_worktree):
            remove_task_worktree(spec, delete_branch=not preserve_branch)


def _emit(payload: dict[str, Any], as_json: bool, code: int) -> int:
    if as_json:
        print(json.dumps(payload, indent=2))
    else:
        print(f"Hermes Run [{payload.get('task_id', '-')}] -> {str(payload.get('status', '')).upper()} (merged={payload.get('merged')})")
        if payload.get("error"):
            print(f"  Error: {payload['error']}")
        for w in payload.get("warnings") or []:
            print(f"  Warning: {w}")
        if payload.get("status") == "merge_blocked" and payload.get("branch"):
            print(f"  Preserved verified branch: {payload['branch']} (clean base repo, then run: git merge --no-ff {payload['branch']})")
        if payload.get("diff_stat"):
            print(f"  Diff:\n{payload['diff_stat']}")
        for prob in (payload.get("verification") or {}).get("problems") or []:
            print(f"  - REJECTED: {prob}")
    return code
