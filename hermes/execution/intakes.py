"""Technology Intelligence Radar intake and Project Exodus engineering task dispatcher."""
from __future__ import annotations

import json
from pathlib import Path
from typing import Any

from .db import ControllerDB, compute_dedupe_key
from .policy import check_task_authorization


def ingest_radar_finding(
    db: ControllerDB,
    *,
    topic: str,
    summary: str,
    source_url: str = "",
    relevance: str = "medium",
    recommended_action: str = "",
    repo_path: str | Path | None = None,
    project_name: str = "Agent-PMO",
    test_command: str = "",
    create_task: bool = False,
    allowed_roots: list[Path] | None = None,
) -> dict[str, Any]:
    """Record a Technology Intelligence Radar research finding and optionally enqueue an actionable task."""
    linked_task: dict[str, Any] | None = None
    created_task = False
    if create_task and recommended_action.strip() and repo_path is not None:
        title = f"[Radar] {topic.strip()}: {recommended_action.strip()}"[:260]
        denial = check_task_authorization(
            repo_path=repo_path,
            title=title,
            description=summary,
            acceptance_criteria=recommended_action,
            test_command=test_command,
            allowed_roots=allowed_roots,
        )
        linked_task, created_task = db.enqueue_task(
            project_name=project_name,
            repo_path=str(repo_path),
            title=title,
            description=f"Radar topic: {topic}\nSource: {source_url}\nSummary: {summary}",
            acceptance_criteria=recommended_action,
            test_command=test_command,
            assigned_agent="gemini" if relevance.lower() == "low" else "codex",
            source="radar",
            priority=50 if relevance.lower() == "high" else 100,
            status="approval_required" if denial else "queued",
            approved=denial is None,
            approval_reason=denial,
        )

    item = db.add_radar_item(
        topic=topic,
        summary=summary,
        source_url=source_url,
        relevance=relevance,
        recommended_action=recommended_action,
        linked_task_id=linked_task["id"] if linked_task else None,
    )
    return {"radar_item": item, "task": linked_task, "task_created": created_task}


def sync_project_exodus_tasks(
    db: ControllerDB,
    *,
    status_file: Path | str | None = None,
    repo_path: Path | str | None = None,
    test_command: str = "",
    max_tasks: int = 3,
    allowed_roots: list[Path] | None = None,
) -> dict[str, Any]:
    """Read-only intake from Project Exodus PROJECT_STATUS.json into deduplicated controller tasks.

    Never modifies PROJECT_STATUS.json or live Project Exodus worktrees.
    """
    default_repo = Path.home() / "Projects" / "project-exodus"
    repo = Path(repo_path).expanduser().resolve() if repo_path else default_repo.resolve()
    sfile = Path(status_file).expanduser().resolve() if status_file else (repo / "PROJECT_STATUS.json")
    if not sfile.is_file():
        raise FileNotFoundError(f"Project Exodus status file not found: {sfile}")

    data = json.loads(sfile.read_text(encoding="utf-8"))
    candidates: list[dict[str, Any]] = []

    # 1. Known defects (highest engineering priority)
    for defect in data.get("known_defects") or []:
        text = str(defect).strip()
        if not text:
            continue
        candidates.append(
            {
                "title": f"[Exodus Defect] {text[:180]}",
                "description": f"Phase: {data.get('current_phase', 'unknown')}\nDefect: {text}",
                "acceptance_criteria": "Fix defect in isolated worktree, execute unit/regression specs, and record verified commit.",
                "priority": 20,
            }
        )

    # 2. Next recommended task
    next_rec = str(data.get("next_recommended_task") or "").strip()
    if next_rec:
        candidates.append(
            {
                "title": f"[Exodus Next] {next_rec[:180]}",
                "description": f"Current task: {data.get('current_task', '')}\nNext recommended: {next_rec}",
                "acceptance_criteria": "Complete next recommended engineering increment with passing regression checks.",
                "priority": 30,
            }
        )

    # 3. Non-blocked 'Unit tested' or 'Not started' roadmap features
    for feat in data.get("features") or []:
        state = str(feat.get("state") or "")
        if state in ("Unit tested", "Not started"):
            name = str(feat.get("name") or "").strip()
            if not name:
                continue
            candidates.append(
                {
                    "title": f"[Exodus Phase {feat.get('phase', '?')}] {name[:170]}",
                    "description": f"State: {state}\nNote: {feat.get('note', '')}\nEvidence: {feat.get('evidence', '')}",
                    "acceptance_criteria": "Advance feature state with real code changes, passing tests, and independent audit.",
                    "priority": 50 if state == "Unit tested" else 80,
                }
            )

    enqueued: list[dict[str, Any]] = []
    skipped_duplicates = 0
    for cand in candidates[: max(1, max_tasks)]:
        denial = check_task_authorization(
            repo_path=repo,
            title=cand["title"],
            description=cand["description"],
            acceptance_criteria=cand["acceptance_criteria"],
            test_command=test_command,
            allowed_roots=allowed_roots,
        )
        dkey = compute_dedupe_key("project-exodus", str(repo), cand["title"], source="exodus")
        task, created = db.enqueue_task(
            project_name="project-exodus",
            repo_path=str(repo),
            title=cand["title"],
            description=cand["description"],
            acceptance_criteria=cand["acceptance_criteria"],
            test_command=test_command,
            assigned_agent="codex",
            reviewer_agent="claude",
            source="exodus",
            priority=cand["priority"],
            status="approval_required" if denial else "queued",
            approved=denial is None,
            approval_reason=denial,
            dedupe_key=dkey,
        )
        if created:
            enqueued.append(task)
        else:
            skipped_duplicates += 1

    return {
        "status_file": str(sfile),
        "current_phase": data.get("current_phase"),
        "enqueued": enqueued,
        "skipped_duplicates": skipped_duplicates,
    }
