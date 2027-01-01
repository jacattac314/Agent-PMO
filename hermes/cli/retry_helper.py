"""Bounded auto-retry helpers and attempt-level ontology recording for `hermes run`."""

from __future__ import annotations

from pathlib import Path
from typing import Any

from hermes.kernel.ontology import OntologyLink, OntologyObject, OntologyStore

MAX_ALLOWED_RETRIES = 3


def is_non_retryable_rejection(verification: Any, *, agent_exit_code: int = 0) -> bool:
    """Never auto-retry anti-cheat test-weakening, secret leakage, or missing sandbox runtime."""
    if agent_exit_code == 126:
        return True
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


def collect_failure_output(verification: Any, agent_stderr: str) -> str:
    """Collect bounded failure diagnostics from failed checks and agent stderr for retry packets."""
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


def record_intermediate_attempt(
    ontology_path: Path | None,
    *,
    task_id: str,
    task_title: str,
    attempt_no: int,
    wt_branch: str,
    agent_name: str,
    agent_exit: int,
    sandbox_backend: str,
    verdict_status: str,
    secret_findings: int,
    problems: list[str],
) -> str | None:
    """Link an intermediate failed retry attempt to the same Task in OntologyStore."""
    if ontology_path is None:
        return None
    try:
        store = OntologyStore(ontology_path)
        task_oid = f"task:{task_id}"
        if store.get_object(task_oid) is None:
            store.put_object(OntologyObject("Task", task_oid, {"task_id": task_id, "title": task_title}))
        wt_oid = f"wt:{task_id}:a{attempt_no}"
        run_oid = f"agent-run:{task_id}:a{attempt_no}"
        ver_oid = f"verdict:{task_id}:a{attempt_no}"
        store.put_object(OntologyObject("Worktree", wt_oid, {"attempt": attempt_no, "branch": wt_branch, "discarded": True}))
        store.put_link(OntologyLink("isolates", task_oid, wt_oid))
        store.put_object(OntologyObject("AgentRun", run_oid, {
            "attempt": attempt_no,
            "branch": wt_branch,
            "agent": agent_name,
            "exit_code": agent_exit,
            "sandbox_backend": sandbox_backend,
        }))
        store.put_link(OntologyLink("executes_in", run_oid, wt_oid))
        store.put_object(OntologyObject("VerificationVerdict", ver_oid, {
            "attempt": attempt_no,
            "status": verdict_status,
            "secret_findings": secret_findings,
            "problems": list(problems),
        }))
        store.put_link(OntologyLink("verifies", ver_oid, run_oid))
        return None
    except Exception as exc:
        return f"ontology attempt write failed: {exc}"
