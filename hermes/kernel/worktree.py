"""Canonical isolated Git worktree primitives and anti-cheat original-test swapping."""

from __future__ import annotations

import os
import re
import shutil
import subprocess
import tempfile
from collections.abc import Iterator
from contextlib import contextmanager
from dataclasses import dataclass
from pathlib import Path
from typing import Any

from hermes.kernel.env import clean_subprocess_env
from hermes.kernel.redaction import redact_text

_NOISE_PARTS = {"__pycache__", ".pytest_cache", ".mypy_cache", ".ruff_cache", ".DS_Store"}
_NOISE_SUFFIXES = {".pyc", ".pyo"}
_TEST_DIRS = {"test", "tests", "__tests__", "spec", "specs", "__specs__"}
_NON_CODE_SUFFIXES = frozenset({
    ".md", ".txt", ".json", ".yaml", ".yml", ".toml", ".xml", ".proto", ".sql", ".csv", ".lock", ".ini", ".cfg",
})
_TEST_NAME = re.compile(
    r"(?:tests?_.+|.+_(?:tests?|specs?)|tests?|.+\.(?:test|spec|cy|e2e-spec))\.\w+|conftest\.py",
    re.I,
)
_CAMEL_TEST_NAME = re.compile(
    r"(?:Test[A-Z][A-Za-z0-9]*|(?:[A-Z][A-Za-z0-9]*)?(?:TestCase|Tests?|Spec|IT))\.(?:java|kt|kts|scala|cs|swift|dart)"
)


@dataclass
class WorktreeSpec:
    repo_dir: Path
    worktree_dir: Path
    branch_name: str
    base_commit: str


def run_git(
    cwd: Path,
    *args: str,
    timeout: int = 30,
    index: Path | None = None,
) -> subprocess.CompletedProcess[str]:
    """Execute git with hooks/fsmonitor disabled, literal pathspecs, and clean env."""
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
    env = clean_subprocess_env()
    if index is not None:
        env["GIT_INDEX_FILE"] = str(index)
    return subprocess.run(
        cmd,
        cwd=str(cwd),
        capture_output=True,
        text=True,
        encoding="utf-8",
        errors="replace",
        timeout=timeout,
        shell=False,
        env=env,
    )


def git_summary(repo_path: Path) -> dict[str, Any]:
    """Return branch, HEAD SHA, and dirty status for a git repository."""
    if not (repo_path / ".git").exists():
        return {"is_git": False, "branch": "", "head_sha": "", "dirty": False, "dirty_files": 0}
    br = run_git(repo_path, "rev-parse", "--abbrev-ref", "HEAD")
    sha = run_git(repo_path, "rev-parse", "HEAD")
    st = run_git(repo_path, "status", "--porcelain")
    dirty_lines = [line for line in st.stdout.splitlines() if line.strip()]
    return {
        "is_git": br.returncode == 0,
        "branch": br.stdout.strip() if br.returncode == 0 else "",
        "head_sha": sha.stdout.strip() if sha.returncode == 0 else "",
        "dirty": bool(dirty_lines),
        "dirty_files": len(dirty_lines),
    }


def count_tests(output: str) -> int:
    """Count passing tests reported by unittest, pytest, Go, Cargo, or Jest/Vitest; skipped tests do not count."""
    ran = re.findall(r"^Ran (\d+) tests? in ", output, re.M)
    if ran:
        skipped = re.findall(r"^OK \(.*?skipped=(\d+)", output, re.M)
        return max(0, int(ran[-1]) - (int(skipped[-1]) if skipped else 0))
    go_passed = re.findall(r"^\s*--- PASS:\s+", output, re.M)
    if go_passed:
        return len(go_passed)
    cargo_passed = re.findall(r"test result:\s+ok\.\s+(\d+)\s+passed;", output)
    if cargo_passed:
        return sum(int(n) for n in cargo_passed)
    passed = re.findall(r"(?<!\S)(\d+) passed\b", output)
    return int(passed[-1]) if passed else 0


def _is_noise_path(rel_path: str) -> bool:
    p = Path(rel_path.rstrip("/"))
    if any(part in _NOISE_PARTS for part in p.parts):
        return True
    return p.suffix.lower() in _NOISE_SUFFIXES


def _names(worktree_dir: Path, *args: str) -> set[str]:
    proc = run_git(worktree_dir, *args)
    if proc.returncode != 0:
        raise RuntimeError(f"git {args[0]} failed: {(proc.stderr or proc.stdout).strip()}")
    return {name for name in proc.stdout.split("\0") if name}


def _is_test_file(rel_path: str, command: list[str]) -> bool:
    p = Path(rel_path)
    in_test_dir = any(part.lower() in _TEST_DIRS for part in p.parts[:-1])
    in_command = rel_path in {os.path.normpath(word) for word in command}
    if in_test_dir or in_command:
        return True
    if p.suffix.lower() in _NON_CODE_SUFFIXES:
        return False
    return bool(_TEST_NAME.fullmatch(p.name)) or bool(_CAMEL_TEST_NAME.fullmatch(p.name))


def _holds_no_tests(rel_path: str) -> bool:
    p = Path(rel_path)
    return (
        p.name in ("__init__.py", "conftest.py")
        or p.name.startswith(".")
        or p.suffix.lower() in (".md", ".txt", ".json", ".csv")
    )


def create_task_worktree(
    repo_dir: Path,
    task_id: str,
    attempt_no: int = 1,
    *,
    worktree_root: Path | None = None,
) -> WorktreeSpec:
    """Create a clean isolated git worktree branched from HEAD."""
    repo = repo_dir.expanduser().resolve()
    if not (repo / ".git").exists():
        raise ValueError(f"Target repository is not a git repo: {repo}")
    head = run_git(repo, "rev-parse", "HEAD")
    if head.returncode != 0:
        raise ValueError(f"Repository has no valid HEAD commit: {(head.stderr or head.stdout).strip()}")
    base_commit = head.stdout.strip()

    wt_root = (worktree_root or (repo.parent / ".hermes-controller-worktrees")).expanduser().resolve()
    wt_root.mkdir(parents=True, exist_ok=True)
    safe_task = task_id.replace("/", "_")
    branch_name = f"hermes/exec-{safe_task}-a{attempt_no}"
    wt_dir = wt_root / f"{repo.name}-{safe_task}-a{attempt_no}"

    if wt_dir.exists():
        run_git(repo, "worktree", "remove", "--force", str(wt_dir))
        shutil.rmtree(wt_dir, ignore_errors=True)
    run_git(repo, "worktree", "prune")
    run_git(repo, "branch", "-D", branch_name)

    add = run_git(repo, "worktree", "add", "-b", branch_name, str(wt_dir), base_commit)
    if add.returncode != 0:
        raise RuntimeError(f"Failed to create isolated worktree: {(add.stderr or add.stdout).strip()}")
    return WorktreeSpec(repo_dir=repo, worktree_dir=wt_dir.resolve(), branch_name=branch_name, base_commit=base_commit)


def inspect_worktree_diff(spec: WorktreeSpec) -> tuple[list[str], str]:
    """Return (changed_files, diff_stat) comparing worktree (tracked + untracked) against base_commit."""
    new = _names(spec.worktree_dir, "ls-files", "-z", "--others", "--exclude-standard")
    untracked = sorted(f for f in new if not _is_noise_path(f))
    tracked_changed = {
        f
        for f in _names(spec.worktree_dir, "diff", "-z", "--name-only", "--no-renames", spec.base_commit)
        if not _is_noise_path(f)
    }
    changed_files = sorted(tracked_changed.union(untracked))
    stat_proc = run_git(spec.worktree_dir, "diff", "--stat", spec.base_commit)
    diff_stat = (stat_proc.stdout or "").strip()
    if untracked:
        extra = f"Untracked files ({len(untracked)}): " + ", ".join(untracked[:10])
        diff_stat = f"{diff_stat}\n{extra}".strip() if diff_stat else extra
    return changed_files, diff_stat


def snapshot_worktree(wt_path: Path) -> str:
    """Create a detached commit snapshot of the current working tree without mutating HEAD or index."""
    def out(*args: str, index: Path | None = None) -> str:
        proc = run_git(wt_path, *args, index=index)
        if proc.returncode != 0:
            raise RuntimeError(f"git {args[0]} failed: {redact_text(proc.stderr.strip())[:300]}")
        return proc.stdout.strip()

    with tempfile.TemporaryDirectory(prefix="hermes-index-") as folder:
        index = Path(folder) / "index"
        # Populate the scratch index from HEAD without copying cached stat entries
        # (copying `.git/index` updates its mtime and defeats Git's racy-git check
        # for same-size, same-tick edits).
        out("read-tree", "HEAD", index=index)
        out("add", "-A", index=index)
        tree = out("write-tree", index=index)
    return out("-c", "user.name=Hermes", "-c", "user.email=hermes@local", "commit-tree", tree, "-p", "HEAD", "-m", "Hermes snapshot")


@contextmanager
def original_tests(copy: Path, base_commit: str, commit_sha: str, command: list[str]) -> Iterator[bool]:
    """Swap any agent-edited test files back to base_commit originals, then restore commit_sha."""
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
        for rel in changed:
            shutil.rmtree((copy / rel).parent / "__pycache__", ignore_errors=True)
        yield True
    finally:
        _names(copy, "reset", "--hard", commit_sha)


def commit_worktree_changes(spec: WorktreeSpec, message: str) -> str:
    """Stage non-noise changes in the isolated worktree and create a verified git commit."""
    changed_files, _ = inspect_worktree_diff(spec)
    if changed_files:
        tracked = _names(spec.worktree_dir, "ls-files", "-z")
        for rel in changed_files:
            if rel not in tracked and not os.path.lexists(spec.worktree_dir / rel):
                continue
            add = run_git(spec.worktree_dir, "add", "--", rel)
            if add.returncode != 0:
                raise RuntimeError(f"git add failed for {rel}: {(add.stderr or add.stdout).strip()}")
        staged = run_git(spec.worktree_dir, "diff", "--cached", "--name-only")
        if (staged.stdout or "").strip():
            commit = run_git(spec.worktree_dir, "commit", "--no-verify", "-m", message)
            if commit.returncode != 0:
                raise RuntimeError(f"git commit failed: {(commit.stderr or commit.stdout).strip()}")
    head = run_git(spec.worktree_dir, "rev-parse", "HEAD")
    if head.returncode != 0:
        raise RuntimeError("Could not read HEAD commit SHA.")
    sha = head.stdout.strip()
    if sha == spec.base_commit:
        raise RuntimeError("No commit was produced (HEAD equals base_commit).")
    return sha


def verify_commit_exists(spec: WorktreeSpec, commit_sha: str) -> bool:
    if not commit_sha or commit_sha == spec.base_commit:
        return False
    check_type = run_git(spec.worktree_dir, "cat-file", "-t", commit_sha)
    if check_type.returncode != 0 or check_type.stdout.strip() != "commit":
        return False
    is_anc = run_git(spec.worktree_dir, "merge-base", "--is-ancestor", spec.base_commit, commit_sha)
    if is_anc.returncode != 0:
        return False
    dirty = _names(spec.worktree_dir, "status", "-z", "--porcelain", "--no-renames", "-uall")
    return all(_is_noise_path(entry[3:]) for entry in dirty)


def merge_preflight(repo_path: Path, base_branch: str, branch: str) -> dict[str, Any]:
    """Check whether merging `branch` into `base_branch` will conflict without mutating the repo."""
    proc = run_git(repo_path, "merge-tree", "--write-tree", base_branch, branch)
    if proc.returncode == 0:
        tree_sha = proc.stdout.splitlines()[0].strip() if proc.stdout.strip() else ""
        return {"clean": True, "tree_sha": tree_sha, "conflicts": []}
    if proc.returncode == 1:
        conflicts = [
            line.strip()
            for line in f"{proc.stdout}\n{proc.stderr}".splitlines()
            if "CONFLICT" in line or line.strip().startswith("100")
        ]
        return {"clean": False, "tree_sha": "", "conflicts": conflicts[:20]}
    return {"clean": True, "tree_sha": "", "conflicts": [], "skipped": redact_text(proc.stderr.strip()[:200])}


def unified_diff_text(wt_path: Path, base_ref: str, *, max_chars: int = 32000) -> str:
    """Return a bounded, redacted unified git diff against `base_ref`."""
    proc = run_git(wt_path, "diff", base_ref)
    raw = redact_text(proc.stdout)
    return raw if len(raw) <= max_chars else raw[:max_chars] + f"\n... [diff truncated {len(raw) - max_chars} chars]"


def remove_task_worktree(spec: WorktreeSpec, *, delete_branch: bool = True) -> None:
    run_git(spec.repo_dir, "worktree", "remove", "--force", str(spec.worktree_dir))
    if spec.worktree_dir.exists():
        shutil.rmtree(spec.worktree_dir, ignore_errors=True)
    run_git(spec.repo_dir, "worktree", "prune")
    if delete_branch:
        run_git(spec.repo_dir, "branch", "-D", spec.branch_name)
