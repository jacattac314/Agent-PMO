"""Agent Reliability Scorecard calculator (Claude vs Codex vs Gemini vs Exec across repos)."""

from __future__ import annotations

import json
from pathlib import Path
from typing import Any

from hermes.kernel.ontology import OntologyStore

_VERIFIED_STATUSES = frozenset({"verified", "verified_unmerged", "merged", "merge_blocked"})
_FAILURE_STATUSES = frozenset({"rejected", "denied", "failed"})


def _load_ontology_metadata(ontology_path: Path | None) -> dict[tuple[str, str], dict[str, Any]]:
    """Extract per-(repo, task_id) agent, secret_findings, and problems from OntologyStore."""
    if ontology_path is None or not ontology_path.is_file():
        return {}
    try:
        snap = OntologyStore(ontology_path).export_snapshot()
    except OSError:
        return {}

    task_repo: dict[str, str] = {}
    for link in snap.get("links") or []:
        if link.get("link_type") == "targets":
            src = str(link.get("source_id") or "")
            dst = str(link.get("target_id") or "")
            if src.startswith("task:") and dst.startswith("repo:"):
                task_repo[src.split(":", 1)[1]] = dst.split(":", 1)[1]

    meta: dict[tuple[str, str], dict[str, Any]] = {}
    for obj in snap.get("objects") or []:
        oid = str(obj.get("object_id") or "")
        otype = str(obj.get("object_type") or "")
        props = obj.get("properties") or {}
        if otype == "AgentRun" and oid.startswith("agent-run:"):
            rest = oid.split(":", 1)[1]
            tid = rest.rsplit(":a", 1)[0] if ":a" in rest else rest
            key = (task_repo.get(tid, ""), tid)
            row = meta.setdefault(key, {"agent": "", "secret_findings": 0, "problems": []})
            if props.get("agent"):
                row["agent"] = str(props["agent"]).strip().lower()
        elif otype == "VerificationVerdict" and oid.startswith("verdict:"):
            rest = oid.split(":", 1)[1]
            tid = rest.rsplit(":a", 1)[0] if ":a" in rest else rest
            key = (task_repo.get(tid, ""), tid)
            row = meta.setdefault(key, {"agent": "", "secret_findings": 0, "problems": []})
            sf = props.get("secret_findings")
            if isinstance(sf, int) and not isinstance(sf, bool):
                row["secret_findings"] = max(row["secret_findings"], sf)
            probs = props.get("problems")
            if isinstance(probs, list):
                row["problems"].extend(str(p) for p in probs)
    return meta


def _summarize_bucket(tasks: list[dict[str, Any]]) -> dict[str, Any]:
    total = len(tasks)
    if total == 0:
        return {
            "total_tasks": 0,
            "verified_tasks": 0,
            "merged_tasks": 0,
            "discarded_tasks": 0,
            "pending_tasks": 0,
            "rejected_tasks": 0,
            "anti_cheat_catches": 0,
            "secret_blocks": 0,
            "first_pass_rate_pct": 0.0,
            "verified_rate_pct": 0.0,
            "merge_rate_pct": 0.0,
            "avg_attempts": 0.0,
        }
    verified = sum(1 for t in tasks if t["was_verified"])
    first_pass = sum(1 for t in tasks if t["was_verified"] and t["attempts"] == 1 and not t["had_failure"])
    merged = sum(1 for t in tasks if t["status"] == "merged")
    discarded = sum(1 for t in tasks if t["status"] == "discarded")
    pending = sum(1 for t in tasks if t["status"] in ("verified", "verified_unmerged", "merge_blocked"))
    rejected = sum(1 for t in tasks if not t["was_verified"])
    anti_cheat = sum(1 for t in tasks if t["anti_cheat"])
    secret_blocks = sum(1 for t in tasks if t["secret_block"])
    avg_attempts = round(sum(t["attempts"] for t in tasks) / total, 2)
    return {
        "total_tasks": total,
        "verified_tasks": verified,
        "merged_tasks": merged,
        "discarded_tasks": discarded,
        "pending_tasks": pending,
        "rejected_tasks": rejected,
        "anti_cheat_catches": anti_cheat,
        "secret_blocks": secret_blocks,
        "first_pass_rate_pct": round((first_pass / total) * 100.0, 1),
        "verified_rate_pct": round((verified / total) * 100.0, 1),
        "merge_rate_pct": round((merged / total) * 100.0, 1),
        "avg_attempts": avg_attempts,
    }


def compute_reliability_scorecard(
    ledger_path: Path,
    ontology_path: Path | None = None,
    *,
    repo_filter: str = "",
) -> dict[str, Any]:
    """Compute per-agent and per-repository reliability metrics from run ledger + ontology."""
    ont_meta = _load_ontology_metadata(ontology_path)
    want_repo = (repo_filter or "").strip()
    tasks_by_key: dict[tuple[str, str], dict[str, Any]] = {}

    if ledger_path.is_file():
        try:
            lines = ledger_path.read_text(encoding="utf-8").splitlines()
        except OSError:
            lines = []
        for idx, line in enumerate(lines):
            if not line.strip():
                continue
            try:
                rec = json.loads(line)
            except json.JSONDecodeError:
                continue
            if not isinstance(rec, dict):
                continue
            repo = str(rec.get("repo") or "unknown").strip() or "unknown"
            if want_repo and repo != want_repo:
                continue
            tid = str(rec.get("task_id") or f"anon-{idx}").strip()
            om = ont_meta.get((repo, tid)) or ont_meta.get(("", tid)) or {}
            agent = str(rec.get("agent") or om.get("agent") or "exec").strip().lower() or "exec"
            status = str(rec.get("status") or rec.get("outcome") or "unknown").strip().lower()
            outcome = str(rec.get("outcome") or "").strip().lower()
            attempts_val = rec.get("attempts")
            attempts = (
                int(attempts_val)
                if isinstance(attempts_val, int) and not isinstance(attempts_val, bool) and attempts_val >= 1
                else 1
            )
            raw_problems = rec.get("problems")
            rec_problems = [str(p) for p in raw_problems] if isinstance(raw_problems, list) else []
            problems = rec_problems + list(om.get("problems") or [])
            sf_raw = rec.get("secret_findings")
            secret_findings = (
                int(sf_raw)
                if isinstance(sf_raw, int) and not isinstance(sf_raw, bool)
                else int(om.get("secret_findings", 0))
            )

            was_verified = outcome == "verified" or status in _VERIFIED_STATUSES
            is_failure = (not was_verified) and (status in _FAILURE_STATUSES or outcome in _FAILURE_STATUSES)
            anti_cheat = any("original tests" in p.lower() for p in problems)
            secret_block = secret_findings > 0 or any("secret scan" in p.lower() for p in problems)

            key = (repo, tid)
            existing = tasks_by_key.get(key)
            if existing is None:
                tasks_by_key[key] = {
                    "task_id": tid,
                    "repo": repo,
                    "agent": agent,
                    "status": status,
                    "was_verified": was_verified,
                    "had_failure": is_failure,
                    "attempts": attempts,
                    "anti_cheat": anti_cheat,
                    "secret_block": secret_block,
                }
            else:
                if existing["had_failure"] and (was_verified or is_failure):
                    existing["attempts"] = max(existing["attempts"] + 1, attempts)
                else:
                    existing["attempts"] = max(existing["attempts"], attempts)
                existing["status"] = status
                if agent != "exec" or existing["agent"] == "exec":
                    existing["agent"] = agent
                existing["was_verified"] = existing["was_verified"] or was_verified
                existing["had_failure"] = existing["had_failure"] or is_failure
                existing["anti_cheat"] = existing["anti_cheat"] or anti_cheat
                existing["secret_block"] = existing["secret_block"] or secret_block

    all_tasks = list(tasks_by_key.values())
    agent_groups: dict[str, list[dict[str, Any]]] = {}
    repo_groups: dict[str, list[dict[str, Any]]] = {}
    for task in all_tasks:
        agent_groups.setdefault(task["agent"], []).append(task)
        repo_groups.setdefault(task["repo"], []).append(task)

    by_agent = [
        {"agent": agent, **_summarize_bucket(rows)}
        for agent, rows in sorted(agent_groups.items(), key=lambda kv: (-len(kv[1]), kv[0]))
    ]
    by_repo = [
        {"repo": repo, **_summarize_bucket(rows)}
        for repo, rows in sorted(repo_groups.items(), key=lambda kv: (-len(kv[1]), kv[0]))
    ]
    return {
        "repo_filter": want_repo or None,
        "summary": _summarize_bucket(all_tasks),
        "by_agent": by_agent,
        "by_repo": by_repo,
    }
