"""Multi-repo registry and idempotent CI/CLI run telemetry ingest for Team Control Plane."""

from __future__ import annotations

import contextlib
import datetime as dt
import json
import os
import re
import tempfile
from collections.abc import Iterator
from pathlib import Path
from typing import Any

try:
    import fcntl
except ImportError:  # pragma: no cover - non-POSIX fallback
    fcntl = None  # type: ignore[assignment]

from hermes.approvals.decision import append_run_ledger
from hermes.kernel.ontology import record_run_lineage
from hermes.kernel.redaction import redact_structure, redact_text
from hermes.kernel.worktree import git_summary

_REPO_NAME_RE = re.compile(r"^[A-Za-z0-9][A-Za-z0-9._-]{0,79}$")
_TASK_ID_RE = re.compile(r"^[A-Za-z0-9][A-Za-z0-9._-]{0,99}$")
_VALID_STATUSES = frozenset({
    "verified",
    "verified_unmerged",
    "merged",
    "merge_blocked",
    "rejected",
    "discarded",
    "denied",
    "failed",
})


@contextlib.contextmanager
def _file_lock(lock_path: Path) -> Iterator[None]:
    lock_path.parent.mkdir(parents=True, exist_ok=True)
    with lock_path.open("a+", encoding="utf-8") as fh:
        if fcntl is not None:
            fcntl.flock(fh.fileno(), fcntl.LOCK_EX)
        try:
            yield
        finally:
            if fcntl is not None:
                fcntl.flock(fh.fileno(), fcntl.LOCK_UN)


def _is_within_roots(candidate: Path, allowed_roots: list[Path]) -> bool:
    resolved = candidate.resolve()
    for root in allowed_roots:
        try:
            resolved.relative_to(root.resolve())
            return True
        except ValueError:
            continue
    return False


class RepoRegistry:
    """Thread/process-safe JSON registry of local and CI-tracked repositories."""

    def __init__(self, registry_path: Path | str, *, allowed_roots: list[Path] | None = None) -> None:
        self.path = Path(registry_path).expanduser().resolve()
        self.allowed_roots = [Path(r).expanduser().resolve() for r in (allowed_roots or [])]
        self._lock_path = self.path.parent / f".{self.path.name}.lock"

    def _read_raw(self) -> dict[str, dict[str, Any]]:
        if not self.path.is_file():
            return {}
        try:
            data = json.loads(self.path.read_text(encoding="utf-8"))
        except (OSError, json.JSONDecodeError):
            return {}
        repos = data.get("repos") if isinstance(data, dict) else None
        return dict(repos) if isinstance(repos, dict) else {}

    def _write_raw(self, repos: dict[str, dict[str, Any]]) -> None:
        self.path.parent.mkdir(parents=True, exist_ok=True)
        payload = json.dumps({"repos": repos}, indent=2, sort_keys=True) + "\n"
        fd, tmp_name = tempfile.mkstemp(prefix=".repos-", suffix=".tmp", dir=str(self.path.parent))
        try:
            with os.fdopen(fd, "w", encoding="utf-8") as fh:
                fh.write(payload)
                fh.flush()
                os.fsync(fh.fileno())
            os.replace(tmp_name, self.path)
        except Exception:
            try:
                os.unlink(tmp_name)
            except OSError:
                pass
            raise

    def register_repo(
        self,
        name: str,
        *,
        local_path: str = "",
        remote_url: str = "",
        default_branch: str = "main",
    ) -> dict[str, Any]:
        """Register or update a repository entry with strict name & allowed-root containment checks."""
        clean_name = (name or "").strip()
        if not _REPO_NAME_RE.fullmatch(clean_name) or ".." in clean_name:
            raise ValueError(f"invalid repository name '{clean_name}'")

        clean_branch = (default_branch or "main").strip()
        if not clean_branch or ".." in clean_branch or clean_branch.startswith("-"):
            raise ValueError(f"invalid default branch '{clean_branch}'")

        clean_remote = (remote_url or "").strip()
        if clean_remote and not (
            clean_remote.startswith("https://")
            or clean_remote.startswith("http://")
            or clean_remote.startswith("git@")
        ):
            raise ValueError("remote_url must start with https://, http://, or git@")

        resolved_local = ""
        is_local_git = False
        if (local_path or "").strip():
            raw_p = Path(local_path).expanduser()
            if not raw_p.exists() or not raw_p.is_dir():
                raise ValueError(f"local_path does not exist or is not a directory: {local_path}")
            resolved = raw_p.resolve()
            if self.allowed_roots and not _is_within_roots(resolved, self.allowed_roots):
                raise ValueError(f"local_path is outside allowed workspace roots: {resolved}")
            resolved_local = str(resolved)
            is_local_git = bool(git_summary(resolved).get("is_git"))

        entry = {
            "name": clean_name,
            "local_path": resolved_local,
            "remote_url": redact_text(clean_remote),
            "default_branch": clean_branch,
            "is_local_git": is_local_git,
            "updated_at": dt.datetime.now(dt.timezone.utc).isoformat(),
        }
        with _file_lock(self._lock_path):
            repos = self._read_raw()
            repos[clean_name] = entry
            self._write_raw(repos)
        return dict(entry)

    def list_repos(self) -> list[dict[str, Any]]:
        """Return registered repositories sorted by name with live git check."""
        with _file_lock(self._lock_path):
            repos = self._read_raw()
        out: list[dict[str, Any]] = []
        for name in sorted(repos):
            item = dict(repos[name])
            lp = str(item.get("local_path") or "").strip()
            if lp:
                p = Path(lp)
                item["is_local_git"] = p.is_dir() and bool(git_summary(p).get("is_git"))
            else:
                item["is_local_git"] = False
            out.append(item)
        return out

    def resolve_local_repo(self, name: str) -> Path | None:
        """Return the resolved local Path for a registered repository, or None."""
        clean_name = (name or "").strip()
        if not clean_name:
            return None
        with _file_lock(self._lock_path):
            rec = self._read_raw().get(clean_name)
        if not isinstance(rec, dict):
            return None
        lp = str(rec.get("local_path") or "").strip()
        if not lp:
            return None
        p = Path(lp).expanduser().resolve()
        if self.allowed_roots and not _is_within_roots(p, self.allowed_roots):
            return None
        return p if p.is_dir() else None


def ingest_run_telemetry(
    ledger_path: Path,
    ontology_path: Path | None,
    payload: dict[str, Any],
) -> dict[str, Any]:
    """Validate, deduplicate, redact, and persist one CI or CLI run telemetry event."""
    if not isinstance(payload, dict):
        raise ValueError("telemetry payload must be a JSON object")

    task_id = str(payload.get("task_id") or "").strip()
    repo_name = str(payload.get("repo") or "").strip()
    if not _TASK_ID_RE.fullmatch(task_id):
        raise ValueError("invalid or missing task_id")
    if not _REPO_NAME_RE.fullmatch(repo_name):
        raise ValueError("invalid or missing repo name")

    status = str(payload.get("status") or payload.get("outcome") or "").strip().lower()
    if status not in _VALID_STATUSES:
        raise ValueError(f"unsupported run status '{status}'")

    outcome = str(payload.get("outcome") or "").strip().lower()
    if not outcome:
        outcome = "verified" if status in ("verified", "verified_unmerged", "merged", "merge_blocked") else status

    base_branch = str(payload.get("base_branch") or "main").strip()
    branch = str(payload.get("branch") or f"hermes/ingest-{task_id}").strip()
    agent_name = str(payload.get("agent") or "exec").strip().lower() or "exec"
    commit_sha = str(payload.get("commit_sha") or "").strip()
    verified_commit = str(payload.get("verified_commit") or "").strip()
    attempts = max(1, int(payload.get("attempts") or 1))
    secret_findings = max(0, int(payload.get("secret_findings") or 0))
    raw_problems = payload.get("problems")
    problems = [redact_text(str(p))[:400] for p in raw_problems[:20]] if isinstance(raw_problems, list) else []
    raw_files = payload.get("changed_files")
    changed_files = [str(f)[:260] for f in raw_files[:200]] if isinstance(raw_files, list) else []
    started_at = str(payload.get("started_at") or dt.datetime.now(dt.timezone.utc).isoformat())
    source = str(payload.get("source") or "ci-ingest").strip()[:60]

    dedup_key = (task_id, repo_name, status, commit_sha, verified_commit)
    ingest_lock = ledger_path.parent / f".{ledger_path.name}.ingest.lock"
    with _file_lock(ingest_lock):
        if ledger_path.is_file():
            try:
                for line in ledger_path.read_text(encoding="utf-8").splitlines():
                    if not line.strip():
                        continue
                    try:
                        rec = json.loads(line)
                    except json.JSONDecodeError:
                        continue
                    if not isinstance(rec, dict):
                        continue
                    seen = (
                        str(rec.get("task_id") or ""),
                        str(rec.get("repo") or ""),
                        str(rec.get("status") or rec.get("outcome") or "").lower(),
                        str(rec.get("commit_sha") or ""),
                        str(rec.get("verified_commit") or ""),
                    )
                    if seen == dedup_key:
                        return {"ingested": True, "duplicate": True, "task_id": task_id, "repo": repo_name, "status": status}
            except OSError as exc:
                raise ValueError(f"failed to read ledger for dedup: {exc}") from exc

        entry = redact_structure(
            {
                "task_id": task_id,
                "repo": repo_name,
                "base_branch": base_branch,
                "started_at": started_at,
                "agent": agent_name,
                "outcome": outcome,
                "status": status,
                "attempts": attempts,
                "branch": branch,
                "commit_sha": commit_sha,
                "verified_commit": verified_commit,
                "secret_findings": secret_findings,
                "problems": problems,
                "changed_files": changed_files,
                "source": source,
            },
            strip_sensitive_keys=True,
        )
        append_run_ledger(ledger_path, entry)

        if ontology_path is not None:
            verdict_st = "verified" if status in ("verified", "verified_unmerged", "merged", "merge_blocked") else "rejected"
            record_run_lineage(
                ontology_path,
                repo_name=repo_name,
                base_branch=base_branch,
                task_id=task_id,
                task_title=redact_text(str(payload.get("title") or f"Ingested run {task_id}"))[:160],
                wt_branch=branch,
                base_commit=str(payload.get("base_commit") or "unknown")[:64],
                agent_name=agent_name,
                agent_exit=int(payload.get("agent_exit", 0 if verdict_st == "verified" else 1)),
                sandbox_backend=str(payload.get("sandbox_backend") or "ci")[:40],
                verdict_status=verdict_st,
                secret_findings=secret_findings,
                problems=problems,
                commit_sha=commit_sha,
                verified_commit=verified_commit,
                merged=(status == "merged"),
            )

    return {"ingested": True, "duplicate": False, "task_id": task_id, "repo": repo_name, "status": status}
