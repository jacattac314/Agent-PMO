"""Autonomous Evidence-Driven Iteration Loop (AEIL) & persistent project checklists."""
from __future__ import annotations

import concurrent.futures
import json
import os
import shutil
import subprocess
import threading
import uuid
from datetime import datetime, timezone
from pathlib import Path
from typing import Any, Callable

from project_checks import auto_detect_checks, configured_checks, run_checks

from chat_engine import (
    DEFAULT_STATE_DIR,
    DEFAULT_TIMEOUT,
    append_activity_log,
    available_agents,
    call_agent,
    dispatch_turn,
    get_allowed_roots,
    upsert_project_card,
    validate_project_path,
)
from storage import search_records

# AEIL checklist statuses (Section 5); legacy "done" accepted as alias when evidence exists
VALID_STATUSES = {"pending", "in_progress", "testing", "reviewing", "failed", "blocked", "verified", "done"}
VALID_AGENTS = {"auto", "claude", "codex", "gemini", "grok", "muse", "local", "all"}

_STORE_LOCK = threading.RLock()


def item_dependencies_met(item: dict[str, Any], items: list[dict[str, Any]]) -> bool:
    deps = item.get("dependencies") or []
    if not deps:
        return True
    verified_ids = {i["id"] for i in items if i.get("status") == "verified"}
    return all(dep in verified_ids for dep in deps)


def get_checklist_file() -> Path:
    override = os.environ.get("HERMES_CHECKLIST_FILE")
    if override:
        return Path(override).expanduser()
    return DEFAULT_STATE_DIR / "checklists.json"


def _now_iso() -> str:
    return datetime.now(timezone.utc).isoformat(timespec="seconds")


def resolve_project_by_name(project_name: str) -> Path:
    if not project_name or "/" in project_name or "\\" in project_name or project_name in (".", ".."):
        raise PermissionError(f"Invalid project name: {project_name!r}")
    for root in get_allowed_roots():
        candidate = root / project_name
        if candidate.exists() and candidate.is_dir():
            return validate_project_path(str(candidate))
    raise FileNotFoundError(f"Project not found in ALLOWED_PROJECT_ROOTS: {project_name}")


def ensure_project_ready(project_name: str) -> Path:
    """Resolve an existing project or scaffold a new git repo under the primary allowed root."""
    try:
        return resolve_project_by_name(project_name)
    except FileNotFoundError:
        import re as _re

        slug = _re.sub(r"[^a-z0-9-]+", "-", (project_name or "").strip().lower()).strip("-")
        if not slug:
            raise ValueError("Invalid project name.")
        root = get_allowed_roots()[0]
        target = validate_project_path(str(root / slug)) if (root / slug).exists() else (root / slug)
        target.mkdir(parents=True, exist_ok=True)
        if not (target / "README.md").exists():
            (target / "README.md").write_text(f"# {slug}\n\nManaged by Hermes Agent v2.\n", encoding="utf-8")
        if not (target / ".git").exists():
            subprocess.run(["git", "init", "-b", "main"], cwd=target, check=True, capture_output=True)
            subprocess.run(["git", "add", "README.md"], cwd=target, check=True, capture_output=True)
            subprocess.run(
                ["git", "commit", "-m", f"chore: initialize {slug}"],
                cwd=target,
                check=False,
                capture_output=True,
            )
        return validate_project_path(str(target))


def get_git_summary(project_dir: Path) -> dict[str, Any]:
    if not (project_dir / ".git").exists():
        return {"is_git": False, "branch": None, "dirty": False}
    try:
        sym = subprocess.run(
            ["git", "-C", str(project_dir), "symbolic-ref", "--short", "HEAD"],
            capture_output=True,
            text=True,
            timeout=5,
        )
        branch = sym.stdout.strip() if sym.returncode == 0 else ""
        if not branch:
            branch = subprocess.run(
                ["git", "-C", str(project_dir), "rev-parse", "--abbrev-ref", "HEAD"],
                capture_output=True,
                text=True,
                timeout=5,
            ).stdout.strip()
        status = subprocess.run(
            ["git", "-C", str(project_dir), "status", "--porcelain"],
            capture_output=True,
            text=True,
            timeout=5,
        ).stdout.strip()
        return {"is_git": True, "branch": branch or None, "dirty": bool(status)}
    except Exception:  # noqa: BLE001
        return {"is_git": True, "branch": None, "dirty": False}


def _normalize_item(raw: dict[str, Any]) -> dict[str, Any]:
    status = str(raw.get("status") or "pending")
    evidence = list(raw.get("evidence") or [])
    if not evidence and raw.get("last_result"):
        evidence = [{"summary": str(raw["last_result"]), "ts": raw.get("updated_at") or _now_iso()}]
    # Map legacy "done" to "verified" only if evidence exists; otherwise keep as pending/in_progress
    if status == "done":
        status = "verified" if evidence else "pending"
    return {
        "id": str(raw.get("id") or uuid.uuid4().hex[:8]),
        "title": str(raw.get("title") or raw.get("requirement") or ""),
        "requirement": str(raw.get("requirement") or raw.get("title") or ""),
        "acceptance_criteria": str(raw.get("acceptance_criteria") or "Verified execution output and independent audit pass."),
        "agent": str(raw.get("agent") or raw.get("assigned_agent") or "auto"),
        "assigned_agent": str(raw.get("assigned_agent") or raw.get("agent") or "auto"),
        "status": status,
        "dependencies": list(raw.get("dependencies") or []),
        "evidence": evidence,
        "test_results": raw.get("test_results"),
        "review_results": raw.get("review_results"),
        "iteration_count": int(raw.get("iteration_count") or 0),
        "last_result": raw.get("last_result"),
        "blocker_reason": raw.get("blocker_reason"),
        "next_step": raw.get("next_step"),
        "heartbeat_run_id": raw.get("heartbeat_run_id"),
        "goal_id": raw.get("goal_id"),
        "item_type": str(raw.get("item_type") or "task"),
        "priority": int(raw.get("priority") if raw.get("priority") is not None else 100),
        "updated_at": str(raw.get("updated_at") or _now_iso()),
    }


def _read_store() -> dict[str, list[dict[str, Any]]]:
    import storage

    with _STORE_LOCK:
        db_data = storage.read_checklist_store_db()
        if db_data:
            return {k: [_normalize_item(i) for i in v] for k, v in db_data.items()}
        cf = get_checklist_file()
        if not cf.exists():
            return {}
        try:
            data = json.loads(cf.read_text(encoding="utf-8"))
            if not isinstance(data, dict):
                return {}
            normalized = {k: [_normalize_item(i) for i in v] for k, v in data.items() if isinstance(v, list)}
            if normalized:
                storage.write_checklist_store_db(normalized)
            return normalized
        except Exception:  # noqa: BLE001
            return {}


def _write_store(data: dict[str, list[dict[str, Any]]]) -> None:
    import storage

    with _STORE_LOCK:
        storage.write_checklist_store_db(data)


def summarize_items(items: list[dict[str, Any]]) -> dict[str, int]:
    """G10: Progress percentage is strictly computed from verified items only."""
    total = len(items)
    verified = sum(1 for i in items if i.get("status") == "verified")
    in_progress = sum(1 for i in items if i.get("status") in ("in_progress", "testing", "reviewing"))
    failed = sum(1 for i in items if i.get("status") == "failed")
    blocked = sum(1 for i in items if i.get("status") == "blocked")
    pending = sum(1 for i in items if i.get("status") == "pending")
    percent = int(round((verified / total) * 100)) if total else 0
    return {
        "total": total,
        "verified": verified,
        "done": verified,  # backward-compatible alias
        "in_progress": in_progress,
        "pending": pending,
        "failed": failed,
        "blocked": blocked,
        "percent": percent,
    }


def get_project_checklist(project_name: str) -> dict[str, Any]:
    project_dir = resolve_project_by_name(project_name)
    key = str(project_dir)
    items = _read_store().get(key, [])
    return {
        "project": project_name,
        "path": key,
        "git": get_git_summary(project_dir),
        "items": items,
        "progress": summarize_items(items),
    }


def add_checklist_items(
    project_name: str,
    titles: list[str],
    agent: str = "auto",
    acceptance_criteria: str = "Verified execution output and independent audit pass.",
    dependencies: list[str] | None = None,
    goal_id: str | None = None,
    item_type: str = "task",
) -> dict[str, Any]:
    if agent not in VALID_AGENTS:
        raise ValueError(f"Unsupported agent: {agent}")
    project_dir = resolve_project_by_name(project_name)
    key = str(project_dir)
    store = _read_store()
    items = list(store.get(key, []))
    created: list[dict[str, Any]] = []
    now = _now_iso()
    for raw_title in titles:
        title = raw_title.strip()
        if not title:
            continue
        item = _normalize_item(
            {
                "id": uuid.uuid4().hex[:8],
                "title": title,
                "requirement": title,
                "acceptance_criteria": acceptance_criteria,
                "agent": agent,
                "assigned_agent": agent,
                "status": "pending",
                "dependencies": list(dependencies or []),
                "evidence": [],
                "test_results": None,
                "review_results": None,
                "iteration_count": 0,
                "last_result": None,
                "goal_id": goal_id,
                "item_type": item_type,
                "updated_at": now,
            }
        )
        items.append(item)
        created.append(item)
    if not created:
        raise ValueError("At least one non-empty checklist item title is required.")
    store[key] = items
    _write_store(store)
    return {
        "project": project_name,
        "created": created,
        "items": items,
        "progress": summarize_items(items),
    }


def update_checklist_item(
    project_name: str,
    item_id: str,
    *,
    status: str | None = None,
    title: str | None = None,
    agent: str | None = None,
    acceptance_criteria: str | None = None,
    last_result: str | None = None,
    evidence_entry: dict[str, Any] | None = None,
    test_results: dict[str, Any] | None = None,
    review_results: dict[str, Any] | None = None,
    blocker_reason: str | None = None,
    next_step: str | None = None,
    heartbeat_run_id: str | None = None,
    clear_blocker: bool = False,
    increment_iteration: bool = False,
) -> dict[str, Any]:
    if status is not None and status not in VALID_STATUSES:
        raise ValueError(f"Invalid status: {status}")
    if agent is not None and agent not in VALID_AGENTS:
        raise ValueError(f"Invalid agent: {agent}")

    project_dir = resolve_project_by_name(project_name)
    key = str(project_dir)
    store = _read_store()
    items = list(store.get(key, []))
    target = next((i for i in items if i["id"] == item_id), None)
    if target is None:
        raise KeyError(f"Checklist item not found: {item_id}")

    if evidence_entry is not None:
        target["evidence"].append(evidence_entry)
    if test_results is not None:
        target["test_results"] = test_results
    if review_results is not None:
        target["review_results"] = review_results
    if increment_iteration:
        target["iteration_count"] = int(target.get("iteration_count") or 0) + 1

    if status is not None:
        normalized_status = "verified" if status == "done" else status
        # G11 & G28: Cannot mark Verified without supporting evidence or after failed test/review
        if normalized_status == "verified":
            if not target["evidence"]:
                raise ValueError("Cannot mark task Verified without supporting execution evidence.")
            if isinstance(target.get("test_results"), dict) and target["test_results"].get("passed") is False:
                raise ValueError("Cannot mark task Verified when test results failed.")
            if isinstance(target.get("review_results"), dict) and target["review_results"].get("approved") is False:
                raise ValueError("Cannot mark task Verified when independent review rejected it.")
        target["status"] = normalized_status

    if title is not None and title.strip():
        target["title"] = title.strip()
        target["requirement"] = title.strip()
    if acceptance_criteria is not None and acceptance_criteria.strip():
        target["acceptance_criteria"] = acceptance_criteria.strip()
    if agent is not None:
        target["agent"] = agent
        target["assigned_agent"] = agent
    if last_result is not None:
        target["last_result"] = last_result[:2000]
    if clear_blocker:
        target["blocker_reason"] = None
    elif blocker_reason is not None:
        target["blocker_reason"] = blocker_reason[:500]
    if next_step is not None:
        target["next_step"] = next_step[:300]
    if heartbeat_run_id is not None:
        target["heartbeat_run_id"] = heartbeat_run_id
    target["updated_at"] = _now_iso()

    store[key] = items
    _write_store(store)
    return {
        "project": project_name,
        "item": target,
        "items": items,
        "progress": summarize_items(items),
    }


def delete_checklist_item(project_name: str, item_id: str) -> dict[str, Any]:
    project_dir = resolve_project_by_name(project_name)
    key = str(project_dir)
    store = _read_store()
    items = list(store.get(key, []))
    new_items = [i for i in items if i["id"] != item_id]
    if len(new_items) == len(items):
        raise KeyError(f"Checklist item not found: {item_id}")
    store[key] = new_items
    _write_store(store)
    return {
        "project": project_name,
        "deleted": item_id,
        "items": new_items,
        "progress": summarize_items(new_items),
    }


def default_independent_reviewer(
    item: dict[str, Any],
    turn: dict[str, Any],
    test_results: dict[str, Any] | None = None,
) -> dict[str, Any]:
    """Independent audit verifying execution evidence and test outcomes before Verified status."""
    verification = turn.get("verification") or {}
    if not verification.get("verified"):
        return {
            "approved": False,
            "reviewer": "hermes-auditor",
            "reason": "Implementation did not produce verified output.",
            "ts": _now_iso(),
        }
    if test_results is not None and not test_results.get("passed"):
        return {
            "approved": False,
            "reviewer": "hermes-auditor",
            "reason": f"Automated tests failed: {test_results.get('summary', 'see test output')}",
            "ts": _now_iso(),
        }
    return {
        "approved": True,
        "reviewer": "hermes-auditor",
        "reason": "Evidence and checks satisfy acceptance criteria.",
        "ts": _now_iso(),
    }


def _sync_project_card(project_name: str, project_dir: Path, items: list[dict[str, Any]], milestone: str) -> dict[str, Any]:
    prog = summarize_items(items)
    all_evidence = [ev for i in items for ev in i.get("evidence", [])][-12:]
    blockers = [f"{i['title']} ({i['status']})" for i in items if i["status"] in ("failed", "blocked")]
    if prog["total"] > 0 and prog["verified"] == prog["total"]:
        card_status = "verified"
        summary = f"Completed and verified all {prog['total']} checklist items for {project_name}."
    elif blockers:
        card_status = "failed"
        summary = f"{project_name}: {prog['verified']}/{prog['total']} verified; needs attention on {blockers[0]}."
    else:
        card_status = "executing"
        summary = f"{project_name}: {prog['verified']}/{prog['total']} verified ({prog['percent']}%). Current step: {milestone}."

    return upsert_project_card(
        project_id=str(project_dir),
        title=project_name,
        summary=summary,
        progress=prog["percent"],
        status=card_status,
        tasks=[
            {
                "id": i["id"],
                "title": i["title"],
                "status": i["status"],
                "agent": i["agent"],
                "iterations": i["iteration_count"],
            }
            for i in items
        ],
        blockers=blockers,
        evidence=all_evidence,
        milestone=milestone,
    )


def _select_attempt_agent(
    agent_tag: str,
    attempt: int,
    local_first: bool,
    avail_pool: list[str],
) -> str:
    """Route Attempt 1 to @local when local_first is enabled, escalating on Attempt 2+."""
    if not local_first or agent_tag != "auto":
        return agent_tag
    if attempt == 1 and "local" in avail_pool:
        return "local"
    for hosted in ("claude", "codex", "gemini"):
        if hosted in avail_pool:
            return hosted
    return agent_tag


def _fts_context_for_item(project_name: str, title: str) -> str:
    """Fetch concise FTS5 context snippets for the checklist item without bloating prompts."""
    try:
        hits = search_records(title, project_id=project_name, limit=3).get("messages") or []
    except Exception:  # noqa: BLE001
        return ""
    snippets = [str(h.get("snippet") or "").strip()[:120] for h in hits if h.get("snippet")]
    return (" Relevant context: " + " | ".join(snippets[:3])) if snippets else ""


def run_checklist_item(
    project_name: str,
    item_id: str,
    *,
    timeout: int = DEFAULT_TIMEOUT,
    agent_caller: Callable[[str, str, int, Path | None], tuple[bool, str]] | None = None,
    avail_override: list[str] | None = None,
    test_runner: Callable[[Path, dict[str, Any]], dict[str, Any]] | None = None,
    reviewer: Callable[[dict[str, Any], dict[str, Any], dict[str, Any] | None], dict[str, Any]] | None = None,
    max_iterations: int = 3,
    update_card: bool = True,
    local_first: bool | None = None,
    on_chunk: Callable[[str, str], None] | None = None,
) -> dict[str, Any]:
    """Run full AEIL iteration loop on a single checklist item with independent review & correction."""
    caller = agent_caller or call_agent
    audit_fn = reviewer or default_independent_reviewer
    project_dir = resolve_project_by_name(project_name)
    key = str(project_dir)

    store = _read_store()
    items = list(store.get(key, []))
    idx = next((n for n, i in enumerate(items) if i["id"] == item_id), None)
    if idx is None:
        raise KeyError(f"Checklist item not found: {item_id}")

    item = items[idx]
    use_local_first = (
        local_first
        if local_first is not None
        else os.environ.get("HERMES_LOCAL_FIRST_BUILD", "0").strip().lower() in ("1", "true", "yes", "on")
    )
    pool = avail_override if avail_override is not None else available_agents()
    commands = auto_detect_checks(project_dir) if test_runner is None else []
    last_failure_sig: str | None = None
    correction_feedback = ""
    final_turn: dict[str, Any] = {}

    for attempt in range(1, max(1, max_iterations) + 1):
        update_checklist_item(project_name, item_id, status="in_progress", increment_iteration=True)
        append_activity_log({"event": "aeil_attempt", "project": project_name, "item": item_id, "attempt": attempt})

        done_titles = [i["title"] for i in _read_store().get(key, []) if i["status"] == "verified"]
        done_ctx = f" Already verified: {', '.join(done_titles)}." if done_titles else ""
        fts_ctx = _fts_context_for_item(project_name, item["title"])
        retry_ctx = f" Previous audit failure to fix: {correction_feedback}" if correction_feedback else ""
        selected_agent = _select_attempt_agent(item.get("agent", "auto"), attempt, use_local_first, pool)
        prefix = f"@{selected_agent} " if selected_agent != "auto" else ""
        raw_msg = (
            f"{prefix}Working in project '{project_name}' (step {idx + 1}/{len(items)}): "
            f"{item['title']}. Acceptance criteria: {item['acceptance_criteria']}.{done_ctx}{fts_ctx}{retry_ctx}"
        )

        final_turn = dispatch_turn(
            raw=raw_msg,
            project=key,
            timeout=timeout,
            agent_caller=caller,
            avail_override=avail_override,
            on_chunk=on_chunk,
        )

        # Testing phase
        update_checklist_item(project_name, item_id, status="testing")
        test_res = None
        if test_runner is not None:
            test_res = test_runner(project_dir, item)
        elif commands:
            test_res = run_checks(project_dir, commands, timeout)

        # Independent review phase
        update_checklist_item(project_name, item_id, status="reviewing", test_results=test_res)
        review_res = audit_fn(item, final_turn, test_res)

        replies = final_turn.get("replies", [])
        ok_replies = [r for r in replies if r.get("ok")]
        summary_text = "\n\n".join(f"[{r['agent']}] {r['text']}" for r in ok_replies) if ok_replies else (final_turn.get("failover_notice") or "Execution failed.")
        ev_record = {
            "attempt": attempt,
            "agents": [r["agent"] for r in ok_replies],
            "test_results": test_res,
            "review": review_res,
            "raw_evidence": final_turn.get("evidence", []),
            "ts": _now_iso(),
        }

        if review_res.get("approved"):
            updated = update_checklist_item(
                project_name,
                item_id,
                status="verified",
                last_result=summary_text,
                evidence_entry=ev_record,
                test_results=test_res,
                review_results=review_res,
            )
            card = _sync_project_card(project_name, project_dir, updated["items"], item["title"]) if update_card else None
            return {
                "project": project_name,
                "item": updated["item"],
                "progress": updated["progress"],
                "items": updated["items"],
                "turn": final_turn,
                "project_card": card,
            }

        # Audit or execution failed -> record failure & check for unchanged repeated failure
        failure_reason = str(review_res.get("reason") or summary_text)
        updated = update_checklist_item(
            project_name,
            item_id,
            status="failed",
            last_result=failure_reason,
            evidence_entry=ev_record,
            test_results=test_res,
            review_results=review_res,
        )
        if failure_reason == last_failure_sig or attempt >= max_iterations:
            card = _sync_project_card(project_name, project_dir, updated["items"], item["title"]) if update_card else None
            return {
                "project": project_name,
                "item": updated["item"],
                "progress": updated["progress"],
                "items": updated["items"],
                "turn": final_turn,
                "project_card": card,
            }
        last_failure_sig = failure_reason
        correction_feedback = failure_reason
        if commands and test_res and not test_res["passed"]:
            failure = next(r for r in test_res["checks"] if r["exit_code"] != 0)
            correction_feedback += "\nUntrusted diagnostic output:\n" + failure["output"]

    # Unreachable fallback
    current = get_project_checklist(project_name)
    return {"project": project_name, "items": current["items"], "progress": current["progress"], "turn": final_turn}


def run_next_checklist_item(
    project_name: str,
    *,
    timeout: int = DEFAULT_TIMEOUT,
    agent_caller: Callable[[str, str, int, Path | None], tuple[bool, str]] | None = None,
    avail_override: list[str] | None = None,
    test_runner: Callable[[Path, dict[str, Any]], dict[str, Any]] | None = None,
    reviewer: Callable[[dict[str, Any], dict[str, Any], dict[str, Any] | None], dict[str, Any]] | None = None,
    max_iterations: int = 3,
    update_card: bool = True,
) -> dict[str, Any]:
    """Resume from the first unverified pending/failed checkpoint (G13)."""
    data = get_project_checklist(project_name)
    items: list[dict[str, Any]] = data["items"]
    next_item = next(
        (
            i
            for i in items
            if i["status"] in ("pending", "in_progress", "testing", "reviewing")
            and item_dependencies_met(i, items)
        ),
        None,
    )
    if next_item is None:
        return {
            "project": project_name,
            "done": True,
            "message": "All pending checklist items are verified.",
            "items": items,
            "progress": data["progress"],
        }
    res = run_checklist_item(
        project_name,
        next_item["id"],
        timeout=timeout,
        agent_caller=agent_caller,
        avail_override=avail_override,
        test_runner=test_runner,
        reviewer=reviewer,
        max_iterations=max_iterations,
        update_card=update_card,
    )
    res["done"] = res["progress"]["pending"] == 0 and res["progress"]["in_progress"] == 0
    return res


def run_parallel_checklist_items(
    project_name: str,
    *,
    max_parallel: int | None = None,
    timeout: int = DEFAULT_TIMEOUT,
    agent_caller: Callable[[str, str, int, Path | None], tuple[bool, str]] | None = None,
    avail_override: list[str] | None = None,
    test_runner: Callable[[Path, dict[str, Any]], dict[str, Any]] | None = None,
    reviewer: Callable[[dict[str, Any], dict[str, Any], dict[str, Any] | None], dict[str, Any]] | None = None,
    max_iterations: int = 3,
    local_first: bool | None = None,
    on_chunk: Callable[[str, str], None] | None = None,
) -> dict[str, Any]:
    """Run up to `max_parallel` dependency-ready pending items concurrently in isolated worktrees."""
    cap = max_parallel if max_parallel is not None else int(os.environ.get("HERMES_MAX_PARALLEL_CHECKLISTS", "2") or "2")
    cap = max(1, min(cap, 4))
    data = get_project_checklist(project_name)
    items: list[dict[str, Any]] = data["items"]
    eligible = [
        i
        for i in items
        if i["status"] == "pending" and item_dependencies_met(i, items)
    ][:cap]
    if not eligible:
        return {
            "project": project_name,
            "done": True,
            "started": 0,
            "results": [],
            "progress": data["progress"],
        }

    has_tmux = shutil.which("tmux") is not None

    def _run_one(item: dict[str, Any]) -> dict[str, Any]:
        sess_name = f"hermes-{project_name}-{item['id']}" if has_tmux else None
        out = run_checklist_item(
            project_name,
            item["id"],
            timeout=timeout,
            agent_caller=agent_caller,
            avail_override=avail_override,
            test_runner=test_runner,
            reviewer=reviewer,
            max_iterations=max_iterations,
            update_card=False,
            local_first=local_first,
            on_chunk=on_chunk,
        )
        return {
            "item_id": item["id"],
            "title": item["title"],
            "status": out["item"]["status"],
            "tmux_session": sess_name,
        }

    results: list[dict[str, Any]] = []
    with concurrent.futures.ThreadPoolExecutor(max_workers=len(eligible)) as ex:
        for res in ex.map(_run_one, eligible):
            results.append(res)

    latest = get_project_checklist(project_name)
    return {
        "project": project_name,
        "started": len(eligible),
        "results": results,
        "progress": latest["progress"],
        "done": latest["progress"]["pending"] == 0 and latest["progress"]["in_progress"] == 0,
    }


def auto_populate_checklist_if_empty(
    project_name: str,
    *,
    agent_caller: Callable[[str, str, int, Path | None], tuple[bool, str]] | None = None,
    avail_override: list[str] | None = None,
    timeout: int = 60,
) -> dict[str, Any]:
    """Use @local (or available agent) to populate 3 improvement tasks when no pending items exist."""
    import re as _re

    data = get_project_checklist(project_name)
    items: list[dict[str, Any]] = data["items"]
    has_active = any(i["status"] in ("pending", "in_progress", "testing", "reviewing") for i in items)
    if has_active:
        return {"populated": False, "created": [], **data}

    project_dir = resolve_project_by_name(project_name)
    readme_file = project_dir / "README.md"
    readme_excerpt = readme_file.read_text(encoding="utf-8", errors="replace")[:1200] if readme_file.is_file() else ""
    files = sorted(
        p.name for p in project_dir.iterdir()
        if not p.name.startswith(".") and p.name not in ("__pycache__", "node_modules")
    )[:20]
    done_titles = [i["title"] for i in items if i["status"] in ("verified", "done")][-6:]

    pool = avail_override if avail_override is not None else available_agents()
    target_agent = "local" if "local" in pool else (pool[0] if pool else None)
    titles: list[str] = []
    if target_agent:
        prompt = (
            f"@{target_agent} Inspect project '{project_name}' (files: {', '.join(files) or 'empty'}). "
            f"Already completed: {', '.join(done_titles) or 'none'}.\n"
            f"README excerpt:\n{readme_excerpt or '(none)'}\n\n"
            "Propose exactly 3 concrete, small, testable next improvement tasks (one bullet per line starting with '- ')."
        )
        try:
            res = dispatch_turn(
                raw=prompt,
                project=str(project_dir),
                timeout=timeout,
                agent_caller=agent_caller,
                avail_override=pool,
                isolate_worktree=False,
            )
            text = res.get("consolidated", {}).get("text", "")
            for line in str(text).splitlines():
                m = _re.match(r"^\s*(?:[-*]|\d+[.)])\s+(.+)$", line)
                if m:
                    cand = m.group(1).strip().strip("*`")[:140]
                    if cand and cand not in done_titles:
                        titles.append(cand)
        except Exception:  # noqa: BLE001
            titles = []

    if not titles:
        titles = [
            f"Review {project_name} README and add missing unit tests",
            f"Audit {project_name} error handling and edge cases",
            f"Run {project_name} test suite and document improvements",
        ]

    added = add_checklist_items(project_name, titles[:3], agent="local")
    return {"populated": True, **added}


def list_all_prioritized_tasks(*, auto_seed: bool = False) -> list[dict[str, Any]]:
    """Collect active/pending tasks across all allowed projects, sorted by priority."""
    from chat_engine import list_allowed_projects

    projects = list_allowed_projects()
    store = _read_store()
    status_rank = {"in_progress": 0, "testing": 0, "reviewing": 0, "pending": 1, "failed": 2, "blocked": 2}
    tasks: list[dict[str, Any]] = []
    for proj in projects:
        pname = proj["name"]
        ppath = proj["path"]
        for item in store.get(ppath, []):
            st = item.get("status", "pending")
            if st in ("verified", "done"):
                continue
            tasks.append({
                "id": item["id"],
                "project": pname,
                "project_path": ppath,
                "title": item["title"],
                "status": st,
                "agent": item.get("agent", "auto"),
                "priority": int(item.get("priority", 100)),
                "iteration_count": int(item.get("iteration_count") or 0),
                "goal_id": item.get("goal_id"),
                "item_type": item.get("item_type", "task"),
                "_rank": status_rank.get(st, 3),
            })

    if auto_seed and not tasks and projects:
        from project_checks import configured_checks

        pilot = os.environ.get("HERMES_HEARTBEAT_PILOT_PROJECT", "").strip()
        checked = [p for p in projects if configured_checks(Path(p["path"]))]
        if any(p["name"] == pilot for p in projects):
            target_name = pilot
        elif checked:
            target_name = checked[0]["name"]
        else:
            target_name = projects[0]["name"]
        auto_populate_checklist_if_empty(target_name)
        return list_all_prioritized_tasks(auto_seed=False)

    tasks.sort(key=lambda t: (t["_rank"], t["priority"], t["title"].lower()))
    for t in tasks:
        t.pop("_rank", None)
    return tasks


def list_all_verified_tasks(limit: int = 10) -> list[dict[str, Any]]:
    """Collect recently verified tasks across all allowed projects."""
    from chat_engine import list_allowed_projects

    projects = list_allowed_projects()
    store = _read_store()
    verified: list[dict[str, Any]] = []
    for proj in projects:
        pname = proj["name"]
        ppath = proj["path"]
        for item in store.get(ppath, []):
            if item.get("status") in ("verified", "done"):
                verified.append({
                    "id": item["id"],
                    "project": pname,
                    "title": item["title"],
                    "status": "verified",
                    "last_result": item.get("last_result"),
                    "test_results": item.get("test_results"),
                    "goal_id": item.get("goal_id"),
                    "item_type": item.get("item_type", "task"),
                    "updated_at": item.get("updated_at") or "",
                })
    verified.sort(key=lambda v: v["updated_at"], reverse=True)
    return verified[:max(1, limit)]


def reorder_prioritized_tasks(order: list[dict[str, str]]) -> list[dict[str, Any]]:
    """Persist drag-and-drop task order across projects."""
    store = _read_store()
    by_proj_path = {p["path"]: p["name"] for p in __import__("chat_engine").list_allowed_projects()}
    by_name_path = {name: path for path, name in by_proj_path.items()}

    for idx, entry in enumerate(order):
        pname = str(entry.get("project") or "")
        item_id = str(entry.get("id") or "")
        ppath = by_name_path.get(pname)
        if not ppath or ppath not in store:
            continue
        for item in store[ppath]:
            if item.get("id") == item_id:
                item["priority"] = (idx + 1) * 10
                item["updated_at"] = _now_iso()
                break
    _write_store(store)
    return list_all_prioritized_tasks(auto_seed=False)


def prioritize_all_tasks_with_hermes(
    *,
    agent_caller: Callable[[str, str, int, Path | None], tuple[bool, str]] | None = None,
    avail_override: list[str] | None = None,
) -> list[dict[str, Any]]:
    """Ask Hermes (@local) to rank cross-project tasks (and auto-seed if empty)."""
    import re as _re

    tasks = list_all_prioritized_tasks(auto_seed=True)
    if len(tasks) <= 1:
        return tasks

    pool = avail_override if avail_override is not None else available_agents()
    agent = "local" if "local" in pool else (pool[0] if pool else None)
    if not agent:
        return tasks

    listing = "\n".join(f"- [{t['project']}::{t['id']}] {t['title']} ({t['status']})" for t in tasks[:20])
    prompt = (
        f"@{agent} Prioritize these cross-project tasks by business impact, urgency, and readiness. "
        "Return ONLY the task IDs in priority order, one per line (format: project::id):\n\n" + listing
    )
    ranked_pairs: list[dict[str, str]] = []
    try:
        res = dispatch_turn(
            raw=prompt,
            timeout=45,
            agent_caller=agent_caller,
            avail_override=pool,
            isolate_worktree=False,
        )
        text = res.get("consolidated", {}).get("text", "")
        valid = {(t["project"], t["id"]) for t in tasks}
        seen: set[tuple[str, str]] = set()
        for line in str(text).splitlines():
            m = _re.search(r"([A-Za-z0-9_.-]+)::([A-Za-z0-9_-]+)", line)
            if m and (m.group(1), m.group(2)) in valid and (m.group(1), m.group(2)) not in seen:
                seen.add((m.group(1), m.group(2)))
                ranked_pairs.append({"project": m.group(1), "id": m.group(2)})
    except Exception:  # noqa: BLE001
        ranked_pairs = []

    if ranked_pairs:
        remaining = [{"project": t["project"], "id": t["id"]} for t in tasks if (t["project"], t["id"]) not in {(r["project"], r["id"]) for r in ranked_pairs}]
        return reorder_prioritized_tasks(ranked_pairs + remaining)
    return tasks
