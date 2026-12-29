"""Read-only paired benchmark of controller records; never authorizes execution."""

from __future__ import annotations

import hashlib
import json
import math
import re
import sqlite3
from contextlib import closing
from pathlib import Path

from hermes.policy.execution import TransitionConflict, require_verified_evidence

_ID = re.compile(r"[a-zA-Z0-9][a-zA-Z0-9_.-]{0,95}")
_SHA = re.compile(r"[0-9a-f]{40}|[0-9a-f]{64}")
_ARMS = ("baseline", "candidate")
_TERMINAL = {"verified", "failed", "stalled", "interrupted"}
_MAX_MANIFEST = 1024 * 1024


def _unique_object(pairs):
    obj = {}
    for key, value in pairs:
        if key in obj:
            raise ValueError("duplicate manifest key")
        obj[key] = value
    return obj


def load_manifest(path: Path, expected_sha256: str) -> dict:
    """Pin an operator-owned case population before observing outcomes."""
    with path.open("rb") as handle:
        raw = handle.read(_MAX_MANIFEST + 1)
    if len(raw) > _MAX_MANIFEST:
        raise ValueError("manifest too large")
    digest = hashlib.sha256(raw).hexdigest()
    if digest != expected_sha256:
        raise ValueError("manifest digest mismatch")
    doc = json.loads(raw, object_pairs_hook=_unique_object)
    if (not isinstance(doc, dict) or set(doc) != {"version", "cases"}
            or type(doc["version"]) is not int or doc["version"] != 1
            or not isinstance(doc["cases"], list) or not 1 <= len(doc["cases"]) <= 1000):
        raise ValueError("invalid benchmark manifest")
    ids, tasks = set(), set()
    for case in doc["cases"]:
        if not isinstance(case, dict) or set(case) != {"id", "baseline", "candidate", "base_commit"}:
            raise ValueError("invalid benchmark case")
        for value in (case["id"], case["baseline"], case["candidate"]):
            if not isinstance(value, str) or not _ID.fullmatch(value):
                raise ValueError("invalid case or task identifier")
        base = case["base_commit"]
        if not isinstance(base, str) or not _SHA.fullmatch(base):
            raise ValueError("invalid base commit")
        if case["id"] in ids or case["baseline"] == case["candidate"] or tasks.intersection(
                (case["baseline"], case["candidate"])):
            raise ValueError("duplicate case or task")
        ids.add(case["id"])
        tasks.update((case["baseline"], case["candidate"]))
    return doc


def _task(conn, task_id):
    return conn.execute(
        """SELECT id, project_name, repo_path, title, description, acceptance_criteria,
                  test_command, base_commit, attempt_count, status, verified_commit FROM tasks WHERE id=?""", (task_id,)
    ).fetchone()


def _same_task(left, right, base):
    fields = ("project_name", "repo_path", "title", "description", "acceptance_criteria", "test_command")
    # The existing controller records base and contract on the task, not per attempt.
    # After a retry they cannot be safely bound to attempt one.
    return (left["attempt_count"] == right["attempt_count"] == 1
            and left["base_commit"] == right["base_commit"] == base
            and all(isinstance(left[field], str) and left[field] == right[field] for field in fields)
            and bool(left["test_command"].strip()))


def _result(state, *, seconds=None):
    return {"state": state, "score": int(state == "pass"), "seconds": seconds}


def _evaluate_attempt(conn, task):
    # First attempt only; a successful retry must not conceal the original failure.
    rows = conn.execute(
        """SELECT status, started_at, finished_at, agent, reviewer, commit_sha,
                  review_commit, changed_files_json, test_exit_code, test_count,
                  review_approved, evidence_gate_passed, evidence_reasons_json, error
             FROM executions WHERE task_id=? AND attempt_no=1 LIMIT 2""", (task["id"],)
    ).fetchall()
    if not rows:
        return _result("missing")
    if len(rows) != 1:
        return _result("invalid")
    row = rows[0]
    if row["status"] not in _TERMINAL:
        return _result("incomplete")
    start, end = row["started_at"], row["finished_at"]
    if (not isinstance(start, (int, float)) or not isinstance(end, (int, float))
            or not math.isfinite(start) or not math.isfinite(end) or end < start
            or not math.isfinite(end - start)):
        return _result("invalid")
    seconds = round(end - start, 3)
    if row["status"] != "verified":
        if row["evidence_gate_passed"] != 0 or task["status"] == "verified":
            return _result("invalid", seconds=seconds)
        return _result("fail", seconds=seconds)
    if task["status"] != "verified" or task["verified_commit"] != row["commit_sha"]:
        return _result("invalid", seconds=seconds)
    try:
        changed = json.loads(row["changed_files_json"])
        reasons = json.loads(row["evidence_reasons_json"])
        if (not isinstance(changed, list) or not changed
                or not all(isinstance(x, str) and x.strip() for x in changed)
                or not isinstance(reasons, list)
                or not isinstance(row["agent"], str) or not row["agent"].strip()
                or not isinstance(row["reviewer"], str)
                or type(row["test_count"]) is not int or type(row["test_exit_code"]) is not int
                or row["review_approved"] != 1 or row["evidence_gate_passed"] != 1):
            return _result("invalid", seconds=seconds)
        require_verified_evidence(
            commit_sha=row["commit_sha"], review_commit=row["review_commit"],
            worker=row["agent"], reviewer=row["reviewer"], changed_files=changed,
            test_exit_code=row["test_exit_code"], test_count=row["test_count"],
            review_approved=row["review_approved"], evidence_gate_passed=row["evidence_gate_passed"],
            evidence_reasons=reasons, error=row["error"],
        )
    except (TransitionConflict, ValueError, TypeError):
        return _result("invalid", seconds=seconds)
    return _result("pass", seconds=seconds)


def evaluate_database(db: Path, manifest_path: Path, manifest_sha256: str) -> dict:
    """Read a consistent SQLite snapshot, with no migrations, writes or agent launches."""
    manifest = load_manifest(manifest_path, manifest_sha256)
    samples = []
    with closing(sqlite3.connect(db.resolve().as_uri() + "?mode=ro", uri=True, timeout=5)) as conn:
        conn.row_factory = sqlite3.Row
        conn.execute("PRAGMA query_only=ON")
        conn.execute("BEGIN")
        for case in manifest["cases"]:
            tasks = {arm: _task(conn, case[arm]) for arm in _ARMS}
            if not all(tasks.values()):
                arms = {arm: _result("missing") for arm in _ARMS}
            elif not _same_task(tasks["baseline"], tasks["candidate"], case["base_commit"]):
                arms = {arm: _result("invalid") for arm in _ARMS}
            else:
                arms = {arm: _evaluate_attempt(conn, tasks[arm]) for arm in _ARMS}
            samples.append({"id": case["id"], **arms})

    total = len(samples)
    counts = {arm: {state: sum(s[arm]["state"] == state for s in samples)
                   for state in ("pass", "fail", "missing", "incomplete", "invalid")} for arm in _ARMS}
    regressions = sum(s["baseline"]["score"] > s["candidate"]["score"] for s in samples)
    improvements = sum(s["baseline"]["score"] < s["candidate"]["score"] for s in samples)
    complete = all(counts[arm]["pass"] + counts[arm]["fail"] == total for arm in _ARMS)
    return {
        "version": 1, "manifest_sha256": manifest_sha256,
        "evidence_scope": "controller-records-only",
        "total": total, "counts": counts,
        "pass_rate": {arm: counts[arm]["pass"] / total for arm in _ARMS},
        "complete": complete, "regressions": regressions, "improvements": improvements,
        "no_regressions": complete and regressions == 0,
        "samples": samples,
    }


def inspect_scores(report: dict, arm: str) -> list[dict]:
    """Inspect precomputed_scores JSON format (one arm per file, all IDs present)."""
    if arm not in _ARMS:
        raise ValueError("unknown benchmark arm")
    if not report["complete"]:
        raise ValueError("incomplete benchmark cannot be exported to Inspect")
    return [{"id": sample["id"], "value": "C" if sample[arm]["score"] else "I",
             "metadata": {"hermes_manifest_sha256": report["manifest_sha256"],
                          "hermes_arm": arm, "evidence_scope": report["evidence_scope"]}}
            for sample in report["samples"]]
