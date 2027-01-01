"""Shared locking, ledger append, and git worktree/branch helpers for Hermes approvals."""

from __future__ import annotations

import contextlib
import json
import re
import shutil
import threading
from collections.abc import Iterator
from pathlib import Path
from typing import Any

try:
    import fcntl
except ImportError:  # pragma: no cover - non-POSIX fallback
    fcntl = None  # type: ignore[assignment]

from hermes.kernel.redaction import redact_structure
from hermes.kernel.worktree import run_git

_PROCESS_LOCK = threading.Lock()


def slugify_source(source_label: str) -> str:
    return re.sub(r"[^a-z0-9]+", "-", (source_label or "").strip().lower()).strip("-") or "cli"


def cleanup_linked_branch_worktrees(target_repo: Path, branch: str) -> None:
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
def decision_lock(ontology_path: Path) -> Iterator[None]:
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
