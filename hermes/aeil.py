"""Unified AEIL (Autonomous Engineering & Inspection Loop) quality gate.

Executes the exact feedback loop from the Hermes 7-layer target architecture:
    Implement -> Test -> Independent audit -> (Correct -> Retest)* -> Verify -> Checkpoint

Combines durable SQLite WAL attempt budgets, cross-platform exclusive locking,
immutable SHA-256 evidence manifests, independent auditor enforcement, and EAC anchoring.
"""

from __future__ import annotations

import contextlib
import hashlib
import hmac
import json
import os
import uuid
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any, Callable, Iterator

from hermes.eac import EACSession, EvidenceRecord
from hermes.policy import normalize_agent_family
from hermes.redaction import bound_text, redact_structure, redact_text
from hermes.storage import HermesStore, canonical_json, utc_now_iso


def sha256_file(path: Path) -> str:
    h = hashlib.sha256()
    with path.open("rb") as fh:
        for chunk in iter(lambda: fh.read(65536), b""):
            h.update(chunk)
    return h.hexdigest()


def write_manifest(evidence_dir: Path, filenames: list[str], manifest_name: str = "manifest.sha256") -> tuple[Path, str]:
    lines: list[str] = []
    for name in sorted(set(filenames)):
        target = evidence_dir / name
        if not target.is_file():
            raise FileNotFoundError(f"Evidence file missing for manifest: {name}")
        lines.append(f"{sha256_file(target)}  {name}\n")
    manifest_path = evidence_dir / manifest_name
    manifest_path.write_text("".join(lines), encoding="utf-8")
    return manifest_path, sha256_file(manifest_path)


def verify_manifest(
    evidence_dir: Path,
    manifest_name: str = "manifest.sha256",
    expected_manifest_sha256: str | None = None,
) -> int:
    """Verify every file hash in manifest.sha256; raises ValueError on any tamper or missing file."""
    manifest_path = evidence_dir / manifest_name
    if not manifest_path.is_file():
        raise ValueError(f"Manifest missing: {manifest_path}")
    if expected_manifest_sha256 is not None:
        actual_manifest_sha = sha256_file(manifest_path)
        if not hmac.compare_digest(actual_manifest_sha.encode("utf-8"), str(expected_manifest_sha256).encode("utf-8")):
            raise ValueError("Manifest root hash mismatch")
    entries = [line.strip() for line in manifest_path.read_text(encoding="utf-8").splitlines() if line.strip()]
    if not entries:
        raise ValueError("Empty evidence manifest")
    for line in entries:
        parts = line.split("  ", 1)
        if len(parts) != 2:
            raise ValueError(f"Malformed manifest line: {line}")
        expected_hash, rel_name = parts
        if ".." in Path(rel_name).parts or Path(rel_name).is_absolute():
            raise ValueError(f"Unsafe manifest path: {rel_name}")
        target = evidence_dir / rel_name
        if not target.is_file():
            raise ValueError(f"Manifest file missing: {rel_name}")
        actual = sha256_file(target)
        if actual != expected_hash:
            raise ValueError(f"Manifest tamper detected for {rel_name}")
    return len(entries)


@contextlib.contextmanager
def cross_platform_file_lock(lock_path: Path) -> Iterator[bool]:
    """Non-blocking exclusive file lock supporting macOS, Linux (fcntl), and Windows (msvcrt)."""
    lock_path.parent.mkdir(parents=True, exist_ok=True)
    fh = lock_path.open("a+", encoding="utf-8")
    acquired = False
    try:
        if os.name == "nt":  # pragma: no cover - Windows branch
            import msvcrt

            try:
                msvcrt.locking(fh.fileno(), msvcrt.LK_NBLCK, 1)
                acquired = True
            except OSError:
                acquired = False
        else:
            import fcntl

            try:
                fcntl.flock(fh.fileno(), fcntl.LOCK_EX | fcntl.LOCK_NB)
                acquired = True
            except BlockingIOError:
                acquired = False
        yield acquired
    finally:
        if acquired:
            if os.name == "nt":  # pragma: no cover - Windows branch
                import msvcrt

                with contextlib.suppress(OSError):
                    msvcrt.locking(fh.fileno(), msvcrt.LK_UNLCK, 1)
            else:
                import fcntl

                with contextlib.suppress(OSError):
                    fcntl.flock(fh.fileno(), fcntl.LOCK_UN)
        fh.close()


@dataclass
class AEILStageResult:
    ok: bool
    summary: str
    exit_code: int = 0
    output: str = ""
    artifacts: dict[str, str] = field(default_factory=dict)  # filename -> content
    commit_sha: str = ""


class AEILGate:
    """Project-agnostic Implement -> Test -> Audit -> Correct -> Retest -> Verify -> Checkpoint engine."""

    def __init__(
        self,
        *,
        store: HermesStore,
        evidence_root: Path,
        implement_fn: Callable[[int, str], AEILStageResult],
        test_fn: Callable[[int, AEILStageResult], AEILStageResult],
        audit_fn: Callable[[int, AEILStageResult, AEILStageResult], AEILStageResult],
        implementer_agent: str = "codex",
        auditor_agent: str = "claude",
        max_attempts: int = 3,
        notify_fn: Callable[[str, dict[str, Any]], bool] | None = None,
        stop_fn: Callable[[], str] | None = None,
        corrective_hook: Callable[[str, int, str], str] | None = None,
    ) -> None:
        if normalize_agent_family(implementer_agent) == normalize_agent_family(auditor_agent):
            raise ValueError("AEIL independent auditor must be distinct from the implementing agent")
        self.store = store
        self.evidence_root = Path(evidence_root)
        self.evidence_root.mkdir(parents=True, exist_ok=True)
        self.implement_fn = implement_fn
        self.test_fn = test_fn
        self.audit_fn = audit_fn
        self.implementer_agent = implementer_agent.strip().lower()
        self.auditor_agent = auditor_agent.strip().lower()
        self.max_attempts = max(1, max_attempts)
        self.notify_fn = notify_fn
        self.stop_fn = stop_fn or (lambda: "")
        self.corrective_hook = corrective_hook

    def _notify_once(self, event_key: str, payload: dict[str, Any]) -> bool:
        if not self.store.record_notification_once(event_key, "aeil", payload):
            return False
        if self.notify_fn is not None:
            self.notify_fn(event_key, payload)
        return True

    def run(
        self,
        *,
        job_key: str,
        project: str,
        sensitive: bool = True,
        retry_blocked: bool = False,
    ) -> dict[str, Any]:
        """Execute bounded AEIL loop with durable checkpoints and tamper-evident manifests."""
        lock_file = self.evidence_root / f"{job_key.replace('/', '_')}.lock"
        with cross_platform_file_lock(lock_file) as acquired:
            if not acquired:
                return {"status": "locked", "job_key": job_key, "project": project}

            existing = self.store.list_aeil_attempts(job_key)
            verified_prev = next((a for a in existing if a["status"] == "verified"), None)
            if verified_prev:
                ev_dir = self.evidence_root / verified_prev["attempt_id"]
                try:
                    file_count = verify_manifest(
                        ev_dir,
                        expected_manifest_sha256=verified_prev.get("manifest_sha256") or None,
                    )
                except ValueError as exc:
                    self._notify_once(
                        f"aeil-tamper:{verified_prev['attempt_id']}",
                        {"type": "blocker", "project": project, "message": str(exc)},
                    )
                    return {
                        "status": "integrity_failed",
                        "job_key": job_key,
                        "attempt_id": verified_prev["attempt_id"],
                        "error": str(exc),
                    }
                return {
                    "status": "already_verified",
                    "job_key": job_key,
                    "attempt_id": verified_prev["attempt_id"],
                    "manifest_files": file_count,
                    "summary": verified_prev["summary"],
                }

            if retry_blocked:
                self.store.archive_failed_aeil_attempts(job_key)
                existing = self.store.list_aeil_attempts(job_key)

            used = sum(1 for a in existing if a["status"] in ("rejected", "interrupted"))
            feedback = existing[-1]["error"] if existing else ""

            for iteration in range(used + 1, self.max_attempts + 1):
                stop = self.stop_fn()
                if stop:
                    return {"status": "stopped", "job_key": job_key, "project": project, "error": stop}
                attempt_id = f"aeil-{utc_now_iso().replace(':', '').replace('-', '')}-{uuid.uuid4().hex[:8]}"
                ev_dir = self.evidence_root / attempt_id
                ev_dir.mkdir(parents=True, exist_ok=True)
                self.store.record_aeil_attempt(
                    attempt_id=attempt_id,
                    job_key=job_key,
                    project=project,
                    iteration=iteration,
                    status="running",
                    implementer=self.implementer_agent,
                    auditor=self.auditor_agent,
                )

                # Step 1: Implement (or Correct on iteration > 1)
                impl_res = self.implement_fn(iteration, feedback)
                if not impl_res.ok:
                    err = f"implement failed (iter {iteration}): {impl_res.summary}"
                    self._record_rejection(attempt_id, job_key, project, iteration, err, ev_dir)
                    feedback = err
                    continue

                # Step 2: Test (or Retest)
                test_res = self.test_fn(iteration, impl_res)
                if not test_res.ok or test_res.exit_code != 0:
                    err = f"test failed (iter {iteration}, exit {test_res.exit_code}): {test_res.summary}"
                    self._record_rejection(attempt_id, job_key, project, iteration, err, ev_dir)
                    feedback = f"{err}\n{bound_text(test_res.output, 600)}"
                    continue

                # Step 3: Independent Audit (distinct agent)
                audit_res = self.audit_fn(iteration, impl_res, test_res)
                if not audit_res.ok:
                    err = f"independent audit rejected (iter {iteration}): {audit_res.summary}"
                    self._record_rejection(attempt_id, job_key, project, iteration, err, ev_dir)
                    feedback = f"{err}\n{bound_text(audit_res.output, 600)}"
                    continue

                # Step 4: Anchor through EAC deterministic decision gate
                eac = EACSession(task_id=job_key, project=project, sensitive=sensitive)
                prop = eac.submit_blind_proposal(
                    author_agent=self.implementer_agent,
                    summary=impl_res.summary,
                    plan=f"AEIL iteration {iteration}",
                    evidence=[
                        EvidenceRecord(
                            command="aeil_test",
                            exit_code=test_res.exit_code,
                            output=test_res.output or test_res.summary,
                            checks_passed=test_res.ok and test_res.exit_code == 0,
                            commit_sha=impl_res.commit_sha,
                        )
                    ],
                )
                eac.reveal()
                eac.submit_challenge(
                    challenger_agent=self.auditor_agent,
                    proposal_id=prop.proposal_id,
                    verdict="support",
                    findings=[audit_res.summary],
                )
                eac_decision = eac.decide(prop.proposal_id)
                if eac_decision["errors"]:
                    err = f"EAC gate rejected: {', '.join(eac_decision['errors'])}"
                    self._record_rejection(attempt_id, job_key, project, iteration, err, ev_dir)
                    feedback = err
                    continue

                # Step 5: Verify & Checkpoint with immutable SHA-256 evidence manifest
                artifact_names: list[str] = []
                for fname, content in {**impl_res.artifacts, **test_res.artifacts, **audit_res.artifacts}.items():
                    safe_name = Path(fname).name
                    (ev_dir / safe_name).write_text(redact_text(content), encoding="utf-8")
                    artifact_names.append(safe_name)

                summary_payload = redact_structure(
                    {
                        "attempt_id": attempt_id,
                        "job_key": job_key,
                        "project": project,
                        "iteration": iteration,
                        "implementer": self.implementer_agent,
                        "auditor": self.auditor_agent,
                        "commit_sha": impl_res.commit_sha,
                        "implement_summary": impl_res.summary,
                        "test_summary": test_res.summary,
                        "audit_summary": audit_res.summary,
                        "eac": eac_decision,
                        "verified_at": utc_now_iso(),
                    }
                )
                (ev_dir / "summary.json").write_text(json.dumps(summary_payload, indent=2, sort_keys=True), encoding="utf-8")
                artifact_names.append("summary.json")
                _, manifest_sha = write_manifest(ev_dir, artifact_names)
                verified_files = verify_manifest(ev_dir, expected_manifest_sha256=manifest_sha)

                self.store.record_aeil_attempt(
                    attempt_id=attempt_id,
                    job_key=job_key,
                    project=project,
                    iteration=iteration,
                    status="verified",
                    implementer=self.implementer_agent,
                    auditor=self.auditor_agent,
                    commit_sha=impl_res.commit_sha,
                    manifest_sha256=manifest_sha,
                    summary=summary_payload,
                )
                self.store.append_audit(
                    event_type="aeil_checkpoint_verified",
                    actor=self.auditor_agent,
                    project=project,
                    job_id=job_key,
                    details={
                        "attempt_id": attempt_id,
                        "iteration": iteration,
                        "manifest_sha256": manifest_sha,
                        "manifest_files": verified_files,
                        "operator_approval_required": sensitive,
                    },
                )
                self._notify_once(
                    f"aeil-verified:{attempt_id}",
                    {
                        "type": "verified",
                        "project": project,
                        "job_key": job_key,
                        "attempt_id": attempt_id,
                        "message": f"AEIL verified {job_key} on iteration {iteration}",
                    },
                )
                return {
                    "status": "verified",
                    "job_key": job_key,
                    "project": project,
                    "attempt_id": attempt_id,
                    "iteration": iteration,
                    "manifest_sha256": manifest_sha,
                    "manifest_files": verified_files,
                    "eac": eac_decision,
                    "summary": summary_payload,
                }

            stop = self.stop_fn()
            if stop:
                return {"status": "stopped", "job_key": job_key, "project": project, "error": stop}

            # Retry budget exhausted
            last_attempts = self.store.list_aeil_attempts(job_key)
            last_error = last_attempts[-1]["error"] if last_attempts else "retry budget exhausted"
            self._notify_once(
                f"aeil-blocked:{job_key}:{canonical_json(last_error)}",
                {"type": "blocker", "project": project, "job_key": job_key, "message": last_error},
            )
            return {
                "status": "blocked",
                "job_key": job_key,
                "project": project,
                "attempts_used": len(last_attempts),
                "error": last_error,
            }

    def _record_rejection(
        self,
        attempt_id: str,
        job_key: str,
        project: str,
        iteration: int,
        err: str,
        ev_dir: Path,
    ) -> None:
        redacted = redact_text(err)
        if self.corrective_hook is not None:
            try:
                handoff = bound_text(redact_text(str(self.corrective_hook(job_key, iteration, redacted) or "")).strip(), 600)
                if handoff:
                    redacted = f"{redacted}\ncorrective_handoff: {handoff}"
            except Exception as hook_exc:
                redacted = f"{redacted}\ncorrective_hook_error: {type(hook_exc).__name__}"
        (ev_dir / "failure.txt").write_text(redacted, encoding="utf-8")
        self.store.record_aeil_attempt(
            attempt_id=attempt_id,
            job_key=job_key,
            project=project,
            iteration=iteration,
            status="rejected",
            implementer=self.implementer_agent,
            auditor=self.auditor_agent,
            error=redacted,
        )
        self.store.append_audit(
            event_type="aeil_attempt_rejected",
            actor=self.auditor_agent,
            project=project,
            job_id=job_key,
            details={"attempt_id": attempt_id, "iteration": iteration, "error": redacted},
        )
