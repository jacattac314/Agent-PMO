"""Multi-repo registry and idempotent CI/CLI run telemetry ingest for Team Control Plane."""

from __future__ import annotations

import contextlib
import datetime as dt
import json
import os
import re
import tempfile
import threading
from collections.abc import Iterator
from pathlib import Path
from typing import Any

try:
    import fcntl
except ImportError:  # pragma: no cover - non-POSIX fallback
    fcntl = None  # type: ignore[assignment]

from hermes.approvals.decision import _decision_lock, append_run_ledger
from hermes.kernel.ontology import OntologyStore, record_run_lineage
from hermes.kernel.redaction import redact_structure, redact_text
from hermes.kernel.worktree import git_summary

_REPO_NAME_RE = re.compile(r"^[A-Za-z0-9][A-Za-z0-9._-]{0,79}$")
_TASK_ID_RE = re.compile(r"^[A-Za-z0-9][A-Za-z0-9._-]{0,99}$")
_GIT_REF_RE = re.compile(r"^[A-Za-z0-9][A-Za-z0-9._/-]{0,119}$")
_SHA_RE = re.compile(r"^[0-9a-fA-F]{7,64}$")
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
_PROCESS_LOCK = threading.Lock()


@contextlib.contextmanager
def _file_lock(lock_path: Path) -> Iterator[None]:
    with _PROCESS_LOCK:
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
    if not allowed_roots:
        return False
    resolved = candidate.resolve(strict=False)
    for root in allowed_roots:
        try:
            resolved.relative_to(root.resolve(strict=False))
            return True
        except ValueError:
            continue
    return False


def _parse_int_field(payload: dict[str, Any], key: str, default: int, *, minimum: int, maximum: int) -> int:
    if key not in payload:
        return default
    raw = payload[key]
    if isinstance(raw, bool) or not isinstance(raw, int):
        raise ValueError(f"field '{key}' must be an integer")
    if raw < minimum or raw > maximum:
        raise ValueError(f"field '{key}' out of range [{minimum}, {maximum}]")
    return raw


def _validate_git_ref(value: str, label: str) -> str:
    clean = (value or "").strip()
    if not _GIT_REF_RE.fullmatch(clean) or ".." in clean or clean.startswith("-") or clean.endswith("/") or "//" in clean:
        raise ValueError(f"invalid {label} '{clean[:40]}'")
    return clean


class RepoRegistry:
    """Thread/process-safe JSON registry of local and CI-tracked repositories."""

    def __init__(self, registry_path: Path | str, *, allowed_roots: list[Path] | None = None) -> None:
        self.path = Path(registry_path).expanduser().resolve()
        self.allowed_roots = [Path(r).expanduser().resolve() for r in (allowed_roots or [])]
        self._lock_path = self.path.parent / f".{self.path.name}.lock"

    def _read_raw(self, *, strict: bool = False) -> dict[str, dict[str, Any]]:
        if not self.path.is_file():
            return {}
        try:
            data = json.loads(self.path.read_text(encoding="utf-8"))
        except (OSError, json.JSONDecodeError) as exc:
            if strict:
                raise ValueError("repository registry file is corrupt; repair before modifying") from exc
            return {}
        repos = data.get("repos") if isinstance(data, dict) else None
        if not isinstance(repos, dict):
            if strict:
                raise ValueError("repository registry file has invalid schema; repair before modifying")
            return {}
        return dict(repos)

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
        """Register or update a repository entry with fail-closed allowed-root containment checks."""
        clean_name = (name or "").strip()
        if not _REPO_NAME_RE.fullmatch(clean_name) or ".." in clean_name:
            raise ValueError(f"invalid repository name '{clean_name}'")

        clean_branch = _validate_git_ref(default_branch or "main", "default_branch")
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
            if not self.allowed_roots:
                raise ValueError("allowed_roots must be configured to register a local_path")
            raw_p = Path(local_path).expanduser()
            resolved = raw_p.resolve(strict=False)
            if not _is_within_roots(resolved, self.allowed_roots):
                raise ValueError("local_path is outside allowed workspace roots")
            if not resolved.exists() or not resolved.is_dir():
                raise ValueError("local_path does not exist or is not a directory")
            resolved_local = str(resolved)
            is_local_git = bool(git_summary(resolved).get("is_git"))

        entry = {
            "name": clean_name,
            "local_path": resolved_local,
            "remote_url": redact_text(clean_remote)[:300],
            "default_branch": clean_branch,
            "is_local_git": is_local_git,
            "updated_at": dt.datetime.now(dt.timezone.utc).isoformat(),
        }
        with _file_lock(self._lock_path):
            repos = self._read_raw(strict=True)
            repos[clean_name] = entry
            self._write_raw(repos)
        return dict(entry)

    def has_repo(self, name: str) -> bool:
        clean_name = (name or "").strip()
        if not clean_name:
            return False
        with _file_lock(self._lock_path):
            return clean_name in self._read_raw()

    def list_repos(self) -> list[dict[str, Any]]:
        """Return registered repositories sorted by name with fail-closed containment check."""
        with _file_lock(self._lock_path):
            repos = self._read_raw()
        out: list[dict[str, Any]] = []
        for name in sorted(repos):
            item = dict(repos[name])
            lp = str(item.get("local_path") or "").strip()
            if lp and self.allowed_roots:
                p = Path(lp).expanduser().resolve(strict=False)
                item["is_local_git"] = _is_within_roots(p, self.allowed_roots) and p.is_dir() and bool(git_summary(p).get("is_git"))
            else:
                item["is_local_git"] = False
            out.append(item)
        return out

    def resolve_local_repo(self, name: str) -> Path | None:
        """Return the resolved local Path for a registered repository within allowed_roots, or None."""
        clean_name = (name or "").strip()
        if not clean_name or not self.allowed_roots:
            return None
        with _file_lock(self._lock_path):
            rec = self._read_raw().get(clean_name)
        if not isinstance(rec, dict):
            return None
        lp = str(rec.get("local_path") or "").strip()
        if not lp:
            return None
        p = Path(lp).expanduser().resolve(strict=False)
        if not _is_within_roots(p, self.allowed_roots):
            return None
        return p if p.is_dir() else None


def ingest_run_telemetry(
    ledger_path: Path,
    ontology_path: Path | None,
    payload: dict[str, Any],
) -> dict[str, Any]:
    """Validate, deduplicate, redact, and persist one non-authoritative CI/CLI telemetry event."""
    if not isinstance(payload, dict):
        raise ValueError("telemetry payload must be a JSON object")

    task_id = str(payload.get("task_id") or "").strip()
    repo_name = str(payload.get("repo") or "").strip()
    if not _TASK_ID_RE.fullmatch(task_id) or ".." in task_id:
        raise ValueError("invalid or missing task_id")
    if not _REPO_NAME_RE.fullmatch(repo_name) or ".." in repo_name:
        raise ValueError("invalid or missing repo name")

    status = str(payload.get("status") or payload.get("outcome") or "").strip().lower()
    if status not in _VALID_STATUSES:
        raise ValueError(f"unsupported run status '{status}'")
    outcome = str(payload.get("outcome") or "").strip().lower()
    if not outcome:
        outcome = "verified" if status in ("verified", "verified_unmerged", "merged", "merge_blocked") else status
    elif outcome not in _VALID_STATUSES:
        raise ValueError(f"unsupported run outcome '{outcome}'")

    base_branch = _validate_git_ref(str(payload.get("base_branch") or "main"), "base_branch")
    branch = _validate_git_ref(str(payload.get("branch") or f"hermes/ingest-{task_id}"), "branch")
    agent_name = str(payload.get("agent") or "exec").strip().lower()[:40] or "exec"
    commit_sha = str(payload.get("commit_sha") or "").strip()
    verified_commit = str(payload.get("verified_commit") or "").strip()
    if commit_sha and not _SHA_RE.fullmatch(commit_sha):
        raise ValueError("invalid commit_sha format")
    if verified_commit and not _SHA_RE.fullmatch(verified_commit):
        raise ValueError("invalid verified_commit format")
    base_commit = str(payload.get("base_commit") or "unknown").strip()[:64]
    if base_commit != "unknown" and not _SHA_RE.fullmatch(base_commit):
        raise ValueError("invalid base_commit format")

    attempts = _parse_int_field(payload, "attempts", 1, minimum=1, maximum=100)
    secret_findings = _parse_int_field(payload, "secret_findings", 0, minimum=0, maximum=10000)
    verdict_st = "verified" if status in ("verified", "verified_unmerged", "merged", "merge_blocked") else "rejected"
    agent_exit = _parse_int_field(payload, "agent_exit", 0 if verdict_st == "verified" else 1, minimum=-255, maximum=255)

    raw_problems = payload.get("problems")
    if raw_problems is not None and not isinstance(raw_problems, list):
        raise ValueError("field 'problems' must be a list")
    problems = [redact_text(str(p))[:400] for p in (raw_problems or [])[:20]]
    raw_files = payload.get("changed_files")
    if raw_files is not None and not isinstance(raw_files, list):
        raise ValueError("field 'changed_files' must be a list")
    changed_files = [str(f)[:260] for f in (raw_files or [])[:200]]
    started_at = str(payload.get("started_at") or dt.datetime.now(dt.timezone.utc).isoformat()).strip()[:64]
    source = str(payload.get("source") or "ci-ingest").strip()[:60] or "ci-ingest"

    dedup_key = (task_id, repo_name, status, commit_sha, verified_commit)
    lock_ctx = _decision_lock(ontology_path) if ontology_path is not None else _file_lock(ledger_path.parent / f".{ledger_path.name}.ingest.lock")
    with lock_ctx:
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

        if ontology_path is not None:
            ont = OntologyStore(ontology_path)
            existing_verdict = ont.get_object(f"verdict:{task_id}")
            if existing_verdict is not None:
                ev_props = existing_verdict.get("properties") or {}
                if ev_props.get("authoritative", True) is not False:
                    raise ValueError(f"task '{task_id}' has an authoritative local verdict and cannot be overwritten via ingest")
                if ev_props.get("status") != "verified" and verdict_st == "verified":
                    raise ValueError(f"ingested task '{task_id}' cannot upgrade a rejected verdict to verified")
                prev_sf = ev_props.get("secret_findings")
                if isinstance(prev_sf, int) and not isinstance(prev_sf, bool) and secret_findings < prev_sf:
                    raise ValueError(f"ingested task '{task_id}' cannot reduce recorded secret_findings")
                try:
                    for obj in ont.lineage(f"task:{task_id}").get("objects", []):
                        if obj.get("object_type") == "Repository":
                            prev_repo = str((obj.get("properties") or {}).get("name") or "")
                            if prev_repo and prev_repo != repo_name:
                                raise ValueError(f"task '{task_id}' already belongs to repository '{prev_repo}'")
                except KeyError:
                    pass

        entry = redact_structure(
            {
                "task_id": task_id, "repo": repo_name, "base_branch": base_branch, "started_at": started_at,
                "agent": agent_name, "outcome": outcome, "status": status, "attempts": attempts,
                "branch": branch, "commit_sha": commit_sha, "verified_commit": verified_commit,
                "secret_findings": secret_findings, "problems": problems, "changed_files": changed_files,
                "source": source, "authoritative": False,
            },
            strip_sensitive_keys=True,
        )
        append_run_ledger(ledger_path, entry)

        if ontology_path is not None:
            record_run_lineage(
                ontology_path,
                repo_name=repo_name,
                base_branch=base_branch,
                task_id=task_id,
                task_title=redact_text(str(payload.get("title") or f"Ingested run {task_id}"))[:160],
                wt_branch=branch,
                base_commit=base_commit,
                agent_name=agent_name,
                agent_exit=agent_exit,
                sandbox_backend=str(payload.get("sandbox_backend") or "ci")[:40],
                verdict_status=verdict_st,
                secret_findings=secret_findings,
                problems=problems,
                approval_id=(f"ingest-{task_id}" if status == "merged" and commit_sha else ""),
                approved=(status == "merged"),
                approval_actor="ci-ingest",
                approval_reason="ingested merged telemetry",
                commit_sha=commit_sha,
                verified_commit=verified_commit,
                merged=(status == "merged"),
                authoritative=False,
                source=source,
            )

    return {"ingested": True, "duplicate": False, "task_id": task_id, "repo": repo_name, "status": status}
