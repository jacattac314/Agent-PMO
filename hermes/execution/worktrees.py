"""Isolated Git worktree manager preventing conflicting edits and protecting main branches."""
from __future__ import annotations

import os
import re
import shutil
import subprocess
from collections.abc import Iterator
from contextlib import contextmanager
from dataclasses import dataclass
from pathlib import Path

from hermes.execution.policy import clean_subprocess_env


@dataclass
class WorktreeSpec:
    repo_dir: Path
    worktree_dir: Path
    branch_name: str
    base_commit: str


def _git(cwd: Path, *args: str, timeout: int = 25) -> subprocess.CompletedProcess[str]:
    return subprocess.run(
        # Repository settings can point hooks at files in the copy, and those would run outside the sandbox.
        # File names are taken literally, so that a name like [id].py is not read as a pattern.
        ["git", "--literal-pathspecs", "-c", "core.hooksPath=/dev/null", "-c", "core.fsmonitor=false", *args],
        cwd=str(cwd),
        capture_output=True,
        text=True,
        encoding="utf-8",
        errors="replace",
        timeout=timeout,
        env=clean_subprocess_env(),
    )


def create_task_worktree(repo_dir: Path, task_id: str, attempt_no: int) -> WorktreeSpec:
    repo = repo_dir.expanduser().resolve()
    if not (repo / ".git").exists():
        raise ValueError(f"Target repository is not a git repo: {repo}")
    head = _git(repo, "rev-parse", "HEAD")
    if head.returncode != 0:
        raise ValueError(f"Repository has no valid HEAD commit: {(head.stderr or head.stdout).strip()}")
    base_commit = head.stdout.strip()

    wt_root = repo.parent / ".hermes-controller-worktrees"
    wt_root.mkdir(parents=True, exist_ok=True)
    safe_task = task_id.replace("/", "_")
    branch_name = f"hermes/exec-{safe_task}-a{attempt_no}"
    wt_dir = wt_root / f"{repo.name}-{safe_task}-a{attempt_no}"

    # Ensure clean slate if a previous crashed attempt left the path/branch behind
    if wt_dir.exists():
        _git(repo, "worktree", "remove", "--force", str(wt_dir))
        shutil.rmtree(wt_dir, ignore_errors=True)
    _git(repo, "worktree", "prune")
    _git(repo, "branch", "-D", branch_name)

    add = _git(repo, "worktree", "add", "-b", branch_name, str(wt_dir), base_commit)
    if add.returncode != 0:
        raise RuntimeError(f"Failed to create isolated worktree: {(add.stderr or add.stdout).strip()}")

    return WorktreeSpec(
        repo_dir=repo,
        worktree_dir=wt_dir.resolve(),
        branch_name=branch_name,
        base_commit=base_commit,
    )


_NOISE_PARTS = {"__pycache__", ".pytest_cache", ".mypy_cache", ".ruff_cache", ".DS_Store"}
_NOISE_SUFFIXES = {".pyc", ".pyo"}


def _is_noise_path(rel_path: str) -> bool:
    p = Path(rel_path.rstrip("/"))
    if any(part in _NOISE_PARTS for part in p.parts):
        return True
    return p.suffix.lower() in _NOISE_SUFFIXES


def _names(worktree_dir: Path, *args: str) -> set[str]:
    """File names from a git command run with -z. Without -z, git writes accented names in escaped form."""
    proc = _git(worktree_dir, *args)
    if proc.returncode != 0:
        raise RuntimeError(f"git {args[0]} failed: {(proc.stderr or proc.stdout).strip()}")
    return {name for name in proc.stdout.split("\0") if name}


def inspect_worktree_diff(spec: WorktreeSpec) -> tuple[list[str], str]:
    """Return (changed_files, diff_stat) comparing current worktree (staged+unstaged+commits) against base_commit."""
    new = _names(spec.worktree_dir, "ls-files", "-z", "--others", "--exclude-standard")
    untracked = sorted(f for f in new if not _is_noise_path(f))
    tracked_changed = {
        f for f in _names(spec.worktree_dir, "diff", "-z", "--name-only", "--no-renames", spec.base_commit) if not _is_noise_path(f)
    }
    changed_files = sorted(tracked_changed.union(untracked))

    stat_proc = _git(spec.worktree_dir, "diff", "--stat", spec.base_commit)
    diff_stat = (stat_proc.stdout or "").strip()
    if untracked:
        extra = f"Untracked files ({len(untracked)}): " + ", ".join(untracked[:10])
        diff_stat = f"{diff_stat}\n{extra}".strip() if diff_stat else extra
    return changed_files, diff_stat


_TEST_DIRS = {"test", "tests", "__tests__", "spec", "specs"}
_TEST_NAME = re.compile(r"(test_.+|.+_test|tests?|.+\.(test|spec))\.\w+|conftest\.py", re.I)


def _is_test_file(rel_path: str, command: list[str]) -> bool:
    p = Path(rel_path)
    in_test_dir = any(part.lower() in _TEST_DIRS for part in p.parts[:-1])
    in_command = rel_path in {os.path.normpath(word) for word in command}
    return in_test_dir or in_command or bool(_TEST_NAME.fullmatch(p.name))


def _holds_no_tests(rel_path: str) -> bool:
    p = Path(rel_path)
    return p.name in ("__init__.py", "conftest.py") or p.name.startswith(".") or p.suffix.lower() in (".md", ".txt", ".json", ".csv")


@contextmanager
def original_tests(copy: Path, base_commit: str, commit_sha: str, command: list[str]) -> Iterator[bool]:
    """Swap the agent's tests for the ones it was given, then put its commit back. Yields False if there is no need."""
    given = {f for f in _names(copy, "ls-tree", "-rz", "--name-only", base_commit) if _is_test_file(f, command)}
    changed = {
        f for f in _names(copy, "diff", "-z", "--name-only", "--no-renames", base_commit, commit_sha) if _is_test_file(f, command)
    }
    if not changed or all(_holds_no_tests(f) for f in given):
        yield False
        return
    try:
        for rel in changed - given:
            (copy / rel).unlink(missing_ok=True)
        if changed & given:
            _names(copy, "checkout", base_commit, "--", *sorted(changed & given))
        for rel in changed:  # Python could otherwise run a cached copy of the agent's version
            shutil.rmtree((copy / rel).parent / "__pycache__", ignore_errors=True)
        yield True
    finally:
        _names(copy, "reset", "--hard", commit_sha)


def commit_worktree_changes(spec: WorktreeSpec, message: str) -> str:
    """Stage non-noise changes in the isolated worktree and create a verified git commit. Returns commit SHA."""
    changed_files, _ = inspect_worktree_diff(spec)
    if changed_files:
        tracked = _names(spec.worktree_dir, "ls-files", "-z")
        for rel in changed_files:
            if rel not in tracked and not os.path.lexists(spec.worktree_dir / rel):
                continue  # the agent already staged this removal, for example with git mv
            add = _git(spec.worktree_dir, "add", "--", rel)
            if add.returncode != 0:
                raise RuntimeError(f"git add failed for {rel}: {(add.stderr or add.stdout).strip()}")
        staged = _git(spec.worktree_dir, "diff", "--cached", "--name-only")
        if (staged.stdout or "").strip():
            commit = _git(
                spec.worktree_dir,
                "-c",
                "user.name=Hermes Controller",
                "-c",
                "user.email=hermes-controller@local",
                "commit",
                "-m",
                message,
            )
            if commit.returncode != 0:
                raise RuntimeError(f"git commit failed: {(commit.stderr or commit.stdout).strip()}")

    head = _git(spec.worktree_dir, "rev-parse", "HEAD")
    if head.returncode != 0:
        raise RuntimeError("Could not read HEAD commit SHA.")
    sha = head.stdout.strip()
    if sha == spec.base_commit:
        raise RuntimeError("No commit was produced (HEAD equals base_commit).")
    return sha


def verify_commit_exists(spec: WorktreeSpec, commit_sha: str) -> bool:
    if not commit_sha or commit_sha == spec.base_commit:
        return False
    check_type = _git(spec.worktree_dir, "cat-file", "-t", commit_sha)
    if check_type.returncode != 0 or check_type.stdout.strip() != "commit":
        return False
    is_anc = _git(spec.worktree_dir, "merge-base", "--is-ancestor", spec.base_commit, commit_sha)
    if is_anc.returncode != 0:
        return False
    dirty = _names(spec.worktree_dir, "status", "-z", "--porcelain", "--no-renames", "-uall")
    return all(_is_noise_path(entry[3:]) for entry in dirty)


def remove_task_worktree(spec: WorktreeSpec, *, delete_branch: bool = True) -> None:
    _git(spec.repo_dir, "worktree", "remove", "--force", str(spec.worktree_dir))
    if spec.worktree_dir.exists():
        shutil.rmtree(spec.worktree_dir, ignore_errors=True)
    _git(spec.repo_dir, "worktree", "prune")
    if delete_branch:
        _git(spec.repo_dir, "branch", "-D", spec.branch_name)
