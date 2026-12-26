"""Isolated git worktree sandbox with trusted check execution and Approve & Merge / Discard lifecycle."""

from __future__ import annotations

import datetime as dt
import re
import shutil
import subprocess
import tempfile
import threading
import time
import uuid
from pathlib import Path
from typing import Any

from hermes.policy import PolicyEngine
from hermes.providers import clean_env
from hermes.redaction import redact_text
from hermes.storage import HermesStore


def _run_git(cwd: Path, *args: str, timeout: int = 30, index: Path | None = None) -> subprocess.CompletedProcess[str]:
    cmd = [
        "git",
        "--literal-pathspecs",
        "-c",
        "core.hooksPath=/dev/null",
        "-c",
        "core.fsmonitor=false",
    ]
    if args and args[0] in ("commit", "merge"):
        cmd.extend(["-c", "user.name=Hermes", "-c", "user.email=hermes@localhost"])
    cmd.extend(args)
    return subprocess.run(
        cmd,
        cwd=str(cwd),
        capture_output=True,
        text=True,
        encoding="utf-8",
        errors="replace",
        timeout=timeout,
        shell=False,
        env=clean_env() | ({"GIT_INDEX_FILE": str(index)} if index else {}),
    )


def git_summary(repo_path: Path) -> dict[str, Any]:
    """Return branch, HEAD SHA, and dirty status for a git repository."""
    if not (repo_path / ".git").exists():
        return {"is_git": False, "branch": "", "head_sha": "", "dirty": False, "dirty_files": 0}
    br = _run_git(repo_path, "rev-parse", "--abbrev-ref", "HEAD")
    sha = _run_git(repo_path, "rev-parse", "HEAD")
    st = _run_git(repo_path, "status", "--porcelain")
    dirty_lines = [line for line in st.stdout.splitlines() if line.strip()]
    return {
        "is_git": br.returncode == 0,
        "branch": br.stdout.strip() if br.returncode == 0 else "",
        "head_sha": sha.stdout.strip() if sha.returncode == 0 else "",
        "dirty": bool(dirty_lines),
        "dirty_files": len(dirty_lines),
    }


def count_tests(output: str) -> int:
    """Passing tests reported by unittest or pytest. Skipped tests do not count."""
    ran = re.findall(r"^Ran (\d+) tests? in ", output, re.M)
    if ran:
        skipped = re.findall(r"^OK \(.*?skipped=(\d+)", output, re.M)
        return max(0, int(ran[-1]) - (int(skipped[-1]) if skipped else 0))
    passed = re.findall(r"(?<!\S)(\d+) passed\b", output)
    return int(passed[-1]) if passed else 0


def _tail(text: str, max_chars: int) -> str:
    """Keep the end of long output: that is where test runners put the result."""
    return text if len(text) <= max_chars else f"[cut {len(text) - max_chars} chars]... {text[-max_chars:]}"


def run_trusted_checks(
    cwd: Path,
    commands: list[list[str]],
    *,
    timeout: int = 120,
    sandbox_mode: str | None = None,
) -> dict[str, Any]:
    """Execute operator-configured check commands (shell=False, clean_env, air-gapped sandbox) and return redacted evidence."""
    if not commands:
        return {"passed": False, "reason": "no operator-configured check commands", "checks": []}
    from hermes.sandbox import SandboxPolicy, SandboxUnavailableError, resolve_sandbox_mode, wrap_command

    mode = resolve_sandbox_mode(sandbox_mode)
    sb_policy = SandboxPolicy(worktree_path=Path(cwd), mode=mode, allow_network_domains=())
    results: list[dict[str, Any]] = []
    all_passed = True
    sandbox_backend = "none"
    for cmd in commands:
        if not cmd or not isinstance(cmd, list) or not all(isinstance(part, str) for part in cmd):
            all_passed = False
            results.append({"command": str(cmd), "exit_code": 2, "passed": False, "output": "invalid command list"})
            continue
        t0 = time.perf_counter()
        tests_run = 0
        cleanup_cfg: Path | None = None
        try:
            wrapped_cmd, sandbox_backend, cleanup_cfg = wrap_command(cmd, sb_policy)
            proc = subprocess.run(
                wrapped_cmd,
                cwd=str(cwd),
                capture_output=True,
                text=True,
                timeout=timeout,
                shell=False,
                env=clean_env(),
            )
            code = int(proc.returncode)
            full = redact_text(f"{proc.stdout}\n{proc.stderr}".strip())
            tests_run = count_tests(full)
            out = _tail(full, 1500)
        except SandboxUnavailableError as exc:
            code = 126
            out = redact_text(str(exc))
        except subprocess.TimeoutExpired:
            code = 124
            out = f"check timed out after {timeout}s"
        except Exception as exc:
            code = 1
            out = redact_text(f"check failed to start: {type(exc).__name__}")
        finally:
            if cleanup_cfg is not None:
                cleanup_cfg.unlink(missing_ok=True)
        passed = code == 0
        if not passed:
            all_passed = False
        results.append(
            {
                "command": " ".join(cmd),
                "exit_code": code,
                "passed": passed,
                "duration_ms": round((time.perf_counter() - t0) * 1000.0, 2),
                "output": out,
                "tests_run": tests_run if passed else 0,
                "sandbox_backend": sandbox_backend,
            }
        )
    return {
        "passed": all_passed,
        "passed_count": sum(1 for r in results if r["passed"]),
        "total_count": len(results),
        "sandbox_mode": mode,
        "sandbox_backend": sandbox_backend,
        "checks": results,
    }


def merge_preflight(repo_path: Path, base_branch: str, branch: str) -> dict[str, Any]:
    """Check whether merging `branch` into `base_branch` will conflict without touching the working tree.

    Uses `git merge-tree --write-tree` (git >= 2.38) so conflicts surface before iPhone 1-tap approval.
    """
    proc = _run_git(repo_path, "merge-tree", "--write-tree", base_branch, branch)
    if proc.returncode == 0:
        tree_sha = proc.stdout.splitlines()[0].strip() if proc.stdout.strip() else ""
        return {"clean": True, "tree_sha": tree_sha, "conflicts": []}
    if proc.returncode == 1:
        conflict_lines = [
            line.strip()
            for line in f"{proc.stdout}\n{proc.stderr}".splitlines()
            if "CONFLICT" in line or line.strip().startswith("100")
        ]
        return {"clean": False, "tree_sha": "", "conflicts": conflict_lines[:20]}
    # Older git or missing ref fallback: report unknown without blocking valid merges.
    return {"clean": True, "tree_sha": "", "conflicts": [], "skipped": redact_text(proc.stderr.strip()[:200])}


def unified_diff_text(wt_path: Path, base_branch: str, *, max_chars: int = 32000) -> str:
    """Return a bounded, redacted unified git diff against `base_branch` for mobile Approve & Merge review."""
    proc = _run_git(wt_path, "diff", base_branch)
    raw = redact_text(proc.stdout)
    if len(raw) <= max_chars:
        return raw
    return raw[:max_chars] + f"\n... [diff truncated {len(raw) - max_chars} chars]"


def _commit_all(wt_path: Path, message: str) -> str:
    """Commit everything in the copy. Returns why that failed, or an empty string."""
    for args in (("status", "--porcelain"), ("add", "-A"), ("commit", "--no-verify", "-m", message), ("status", "--porcelain")):
        proc = _run_git(wt_path, *args)
        if proc.returncode != 0:
            return redact_text((proc.stderr or proc.stdout).strip())[:400] or f"git {args[0]} failed"
        if args[0] == "status":
            left = proc.stdout.strip()
            if not left:
                return ""
    return f"some changes were left out: {redact_text(left)[:400]}"


def _snapshot(wt_path: Path) -> str:
    """What a merge would add right now, as a commit on no branch. The copy and what is staged in it stay as they are."""

    def out(*args: str, index: Path | None = None) -> str:
        proc = _run_git(wt_path, *args, index=index)
        if proc.returncode != 0:
            raise RuntimeError(f"git {args[0]} failed: {redact_text(proc.stderr.strip())[:300]}")
        return proc.stdout.strip()

    with tempfile.TemporaryDirectory(prefix="hermes-index-") as folder:
        index = Path(folder) / "index"
        shutil.copyfile(wt_path / out("rev-parse", "--git-path", "index"), index)
        out("add", "-A", index=index)
        tree = out("write-tree", index=index)
    return out("-c", "user.name=Hermes", "-c", "user.email=hermes@local", "commit-tree", tree, "-p", "HEAD", "-m", "Hermes snapshot")


class WorktreeManager:
    """Creates isolated git worktrees per change and enforces Approve & Merge or Discard."""

    def __init__(self, *, store: HermesStore, worktree_root: Path) -> None:
        self.store = store
        self.worktree_root = Path(worktree_root)
        self.worktree_root.mkdir(parents=True, exist_ok=True)
        self._merge_lock = threading.Lock()

    def create_worktree(
        self,
        *,
        project: str,
        repo_path: Path,
        item_id: str = "",
        base_branch: str | None = None,
    ) -> dict[str, Any]:
        summary = git_summary(repo_path)
        if not summary["is_git"]:
            raise ValueError(f"Project '{project}' is not a git repository")
        base = base_branch or summary["branch"] or "main"
        wt_id = f"wt-{uuid.uuid4().hex[:10]}"
        branch = f"hermes/{wt_id}"
        wt_path = self.worktree_root / project / wt_id
        wt_path.parent.mkdir(parents=True, exist_ok=True)

        proc = _run_git(repo_path, "worktree", "add", "-b", branch, str(wt_path), base)
        if proc.returncode != 0:
            raise RuntimeError(f"git worktree add failed: {redact_text(proc.stderr.strip())}")

        record = {
            "worktree_id": wt_id,
            "project": project,
            "branch": branch,
            "path": str(wt_path),
            "base_branch": base,
            "item_id": item_id,
            "status": "active",
            "approval_id": "",
            "diff_summary": "",
            "check_evidence": {},
        }
        self.store.save_worktree(record)
        self.store.append_audit(
            event_type="worktree_created",
            actor="hermes",
            project=project,
            details={"worktree_id": wt_id, "branch": branch, "base_branch": base, "item_id": item_id},
        )
        return record

    def inspect_and_check(
        self,
        worktree_id: str,
        *,
        check_commands: list[list[str]],
        commit_message: str | None = None,
        run_secret_scan: bool = True,
        sandbox_mode: str | None = None,
    ) -> dict[str, Any]:
        wt = self.store.get_worktree(worktree_id)
        if not wt:
            raise KeyError(f"Unknown worktree_id: {worktree_id}")
        wt_path = Path(wt["path"])
        commit_error = _commit_all(wt_path, commit_message) if commit_message else ""

        diff_proc = _run_git(wt_path, "diff", "--stat", wt["base_branch"])
        status_proc = _run_git(wt_path, "status", "--short")
        diff_text = "\n".join(p for p in (diff_proc.stdout.strip(), status_proc.stdout.strip()) if p)
        evidence = run_trusted_checks(wt_path, check_commands, sandbox_mode=sandbox_mode)
        if evidence["passed"]:
            self._check_original_tests(wt, check_commands, evidence, sandbox_mode)

        if run_secret_scan:
            from hermes.secret_scan import scan_directory_for_secrets

            secret_res = scan_directory_for_secrets(wt_path)
            evidence["secret_scan"] = secret_res
            if not secret_res["passed"]:
                evidence["passed"] = False
                evidence["reason"] = f"pre-merge secret scan detected {secret_res['finding_count']} potential secret(s)"

        preflight = merge_preflight(wt_path, wt["base_branch"], wt["branch"])
        evidence["merge_preflight"] = preflight
        if not preflight["clean"]:
            evidence["passed"] = False
            evidence["reason"] = "merge preflight detected conflicts against base branch"

        if commit_error:
            evidence["passed"] = False
            evidence["reason"] = f"the changes could not be committed: {commit_error}"

        wt["diff_summary"] = diff_text or "no changes"
        wt["check_evidence"] = evidence
        wt["status"] = "ready_for_approval" if evidence["passed"] else "checks_failed"
        self.store.save_worktree(wt)
        return wt

    @staticmethod
    def _check_original_tests(wt: dict[str, Any], commands: list[list[str]], evidence: dict[str, Any], sandbox_mode: str | None) -> None:
        """Passing is not enough if the agent changed the tests: the ones it was given must pass on its code too."""
        from hermes.verification import git_out, rerun_original_tests

        wt_path, problems = Path(wt["path"]), []
        try:
            sha = _snapshot(wt_path)
            base = git_out(wt_path, "merge-base", wt["base_branch"], sha)  # the base branch may have moved on since
        except (OSError, RuntimeError) as exc:
            evidence.update(passed=False, reason=f"the original tests could not be put back: {redact_text(str(exc))[:300]}")
            return
        for command in commands:
            ran, problem = rerun_original_tests(wt_path, base, sha, " ".join(command), command, sandbox_mode=sandbox_mode)
            if ran:
                evidence["checks"].append({**ran, "command": f"{ran['command']} (original tests)"})
            if problem:
                problems.append(problem)
        evidence["total_count"] = len(evidence["checks"])
        evidence["passed_count"] = sum(1 for c in evidence["checks"] if c["passed"])
        if problems:
            evidence.update(passed=False, reason="; ".join(problems))

    def get_unified_diff(self, worktree_id: str, *, max_chars: int = 32000) -> str:
        """Return bounded redacted unified diff for an existing worktree."""
        wt = self.store.get_worktree(worktree_id)
        if not wt:
            raise KeyError(f"Unknown worktree_id: {worktree_id}")
        wt_path = Path(wt["path"])
        if not wt_path.exists():
            return ""
        return unified_diff_text(wt_path, wt["base_branch"], max_chars=max_chars)

    def approve_and_merge(
        self,
        worktree_id: str,
        *,
        repo_path: Path,
        job: dict[str, Any],
        approval: dict[str, Any] | None,
        policy_engine: PolicyEngine,
        now: dt.datetime | None = None,
    ) -> dict[str, Any]:
        """Merge an isolated worktree ONLY after valid human approval, passing checks, and clean preflight."""
        with self._merge_lock:
            wt = self.store.get_worktree(worktree_id)
            if not wt:
                raise KeyError(f"Unknown worktree_id: {worktree_id}")
            if wt.get("status") in ("merged", "discarded"):
                raise ValueError(f"Merge blocked: worktree {worktree_id} is already {wt['status']}")
            if job.get("action") != "worktree_merge" or job.get("project") != wt["project"]:
                self.store.append_audit(
                    event_type="worktree_merge_blocked",
                    actor=str((approval or {}).get("actor", "unknown")),
                    project=wt["project"],
                    job_id=job.get("job_id", ""),
                    details={"worktree_id": worktree_id, "reason": "job action or project mismatch"},
                )
                raise PermissionError("Merge blocked: job action or project does not match worktree")
            payload = job.get("payload")
            if isinstance(payload, dict) and "worktree_id" in payload and payload["worktree_id"] != worktree_id:
                self.store.append_audit(
                    event_type="worktree_merge_blocked",
                    actor=str((approval or {}).get("actor", "unknown")),
                    project=wt["project"],
                    job_id=job.get("job_id", ""),
                    details={"worktree_id": worktree_id, "reason": "job payload worktree_id mismatch"},
                )
                raise PermissionError("Merge blocked: job payload worktree_id does not match worktree")
            ok_apr, apr_reason = policy_engine.validate_approval(approval, job=job, now=now)
            if not ok_apr:
                self.store.append_audit(
                    event_type="worktree_merge_blocked",
                    actor=str((approval or {}).get("actor", "unknown")),
                    project=wt["project"],
                    job_id=job.get("job_id", ""),
                    details={"worktree_id": worktree_id, "reason": apr_reason},
                )
                raise PermissionError(f"Merge blocked: {apr_reason}")

            evidence = wt.get("check_evidence") or {}
            if not evidence.get("passed"):
                raise ValueError("Merge blocked: trusted checks have not passed for this worktree")
            secret_scan = evidence.get("secret_scan")
            if isinstance(secret_scan, dict) and not secret_scan.get("passed", True):
                raise ValueError("Merge blocked: pre-merge secret scan failed for this worktree")

            wt_path = Path(wt["path"])
            verified_sha = evidence.get("commit_sha")
            if verified_sha:
                # Verified by the delivery controller: merge exactly that commit, never later or uncommitted edits.
                tip = _run_git(repo_path, "rev-parse", wt["branch"]).stdout.strip()
                dirty = wt_path.exists() and _run_git(wt_path, "status", "--porcelain").stdout.strip()
                if tip != verified_sha or dirty:
                    raise ValueError("Merge blocked: the branch changed after it was verified")
            # Ensure any unstaged worktree changes are committed on the worktree branch first.
            if wt_path.exists():
                commit_error = _commit_all(wt_path, f"Hermes verified worktree {worktree_id}")
                if commit_error:
                    raise ValueError(f"Merge blocked: the last changes could not be committed, so the copy was kept: {commit_error}")

            # Guard against dirty live repo_path and run conflict preflight before modifying base checkout.
            repo_status = _run_git(repo_path, "status", "--porcelain")
            if repo_status.returncode != 0:
                raise RuntimeError(f"Merge stopped, the work is kept: {redact_text(repo_status.stderr.strip())}")
            if repo_status.stdout.strip():
                raise RuntimeError("Merge blocked: base repository has uncommitted changes; commit or stash them first")

            preflight = merge_preflight(repo_path, wt["base_branch"], wt["branch"])
            if not preflight["clean"]:
                raise RuntimeError(f"Merge conflict on {wt['branch']} (preflight): {', '.join(preflight['conflicts'])}")

            checkout = _run_git(repo_path, "checkout", wt["base_branch"])
            if checkout.returncode != 0:
                raise RuntimeError(f"Failed to checkout base branch: {redact_text(checkout.stderr)}")

            merge = _run_git(repo_path, "merge", "--no-ff", wt["branch"], "-m", f"Approve & Merge {wt['branch']}")
            if merge.returncode != 0:
                _run_git(repo_path, "merge", "--abort")
                raise RuntimeError(f"Merge conflict on {wt['branch']}: {redact_text(merge.stderr)}")

            # Clean up worktree and temporary branch, but only once the project really contains the work.
            if _run_git(repo_path, "merge-base", "--is-ancestor", wt["branch"], wt["base_branch"]).returncode != 0:
                raise RuntimeError(f"Merge stopped, the work is kept: {wt['base_branch']} does not contain {wt['branch']}")
            self._remove_worktree_fs(repo_path, wt_path, wt["branch"])
            wt["status"] = "merged"
            wt["approval_id"] = str((approval or {}).get("approval_id", ""))
            self.store.save_worktree(wt)
            self.store.append_audit(
                event_type="worktree_merged",
                actor=str((approval or {}).get("actor", "operator")),
                project=wt["project"],
                job_id=job.get("job_id", ""),
                details={"worktree_id": worktree_id, "branch": wt["branch"], "base_branch": wt["base_branch"]},
            )
            return wt

    def discard(self, worktree_id: str, *, repo_path: Path, actor: str = "operator") -> dict[str, Any]:
        wt = self.store.get_worktree(worktree_id)
        if not wt:
            raise KeyError(f"Unknown worktree_id: {worktree_id}")
        self._remove_worktree_fs(repo_path, Path(wt["path"]), wt["branch"])
        wt["status"] = "discarded"
        self.store.save_worktree(wt)
        self.store.append_audit(
            event_type="worktree_discarded",
            actor=actor,
            project=wt["project"],
            details={"worktree_id": worktree_id, "branch": wt["branch"]},
        )
        return wt

    @staticmethod
    def _remove_worktree_fs(repo_path: Path, wt_path: Path, branch: str) -> None:
        if wt_path.exists():
            proc = _run_git(repo_path, "worktree", "remove", "--force", str(wt_path))
            if proc.returncode != 0:
                shutil.rmtree(wt_path, ignore_errors=True)
                _run_git(repo_path, "worktree", "prune")
        _run_git(repo_path, "branch", "-D", branch)
