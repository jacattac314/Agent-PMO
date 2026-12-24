"""Per-project checklist engine supporting evidence-backed checks and parallel worktree/tmux execution."""

from __future__ import annotations

import concurrent.futures
import shutil
from pathlib import Path
from typing import Any, Callable

from hermes.router import MultiAgentRouter
from hermes.storage import HermesStore
from hermes.worktree import WorktreeManager, git_summary, run_trusted_checks

VALID_CHECKLIST_AGENTS = frozenset({"auto", "claude", "codex", "gemini", "grok", "muse", "local", "antigravity", "all"})
VALID_CHECKLIST_STATUSES = frozenset({"pending", "in_progress", "verified", "done", "failed", "blocked"})


class ChecklistEngine:
    """Manages per-project checklists, trusted check verification, and parallel isolated runs."""

    def __init__(
        self,
        *,
        store: HermesStore,
        router: MultiAgentRouter,
        worktrees: WorktreeManager | None = None,
        project_checks: dict[str, list[list[str]]] | None = None,
    ) -> None:
        self.store = store
        self.router = router
        self.worktrees = worktrees
        self.project_checks = {k: list(v) for k, v in (project_checks or {}).items()}

    def configure_checks(self, project: str, commands: list[list[str]]) -> None:
        self.project_checks[project] = list(commands)

    def add_items(
        self,
        project: str,
        *,
        title: str | None = None,
        items: list[dict[str, Any]] | None = None,
        agent: str = "auto",
        node_id: str = "mac-studio",
    ) -> list[dict[str, Any]]:
        created: list[dict[str, Any]] = []
        entries = list(items or [])
        if title:
            entries.insert(0, {"title": title, "agent": agent, "node_id": node_id})
        if not entries:
            raise ValueError("Provide either 'title' or non-empty 'items'")
        for entry in entries:
            item_title = str(entry.get("title", "")).strip()
            item_agent = str(entry.get("agent", agent or "auto")).strip().lower()
            item_node = str(entry.get("node_id", node_id or "mac-studio")).strip()
            if not item_title:
                raise ValueError("Checklist item title cannot be empty")
            if item_agent not in VALID_CHECKLIST_AGENTS:
                raise ValueError(f"Unsupported checklist agent '{item_agent}'")
            created.append(
                self.store.add_checklist_item(
                    project=project,
                    title=item_title,
                    agent=item_agent,
                    node_id=item_node,
                )
            )
        return created

    def get_summary(self, project: str, *, repo_path: Path | None = None) -> dict[str, Any]:
        items = self.store.list_checklist(project)
        counts: dict[str, int] = {s: 0 for s in ("pending", "in_progress", "verified", "done", "failed", "blocked")}
        for item in items:
            st = item["status"]
            counts[st] = counts.get(st, 0) + 1
        completed = counts["verified"] + counts["done"]
        return {
            "project": project,
            "git": git_summary(repo_path) if repo_path else {"is_git": False},
            "items": items,
            "progress": {
                "total": len(items),
                "completed": completed,
                "percent": round((completed / len(items)) * 100, 1) if items else 0.0,
                "counts": counts,
            },
        }

    def run_item(
        self,
        project: str,
        item_id: str,
        *,
        repo_path: Path,
        timeout: int = 120,
        use_worktree: bool = True,
        check_commands: list[list[str]] | None = None,
        on_worktree_ready: Callable[[Path, dict[str, Any]], None] | None = None,
    ) -> dict[str, Any]:
        """Run one checklist item; moves to `verified` ONLY on passing operator-configured check evidence."""
        item = self.store.get_checklist_item(project, item_id)
        if not item:
            raise KeyError(f"Checklist item '{item_id}' not found in project '{project}'")

        self.store.update_checklist_item(project, item_id, status="in_progress")
        run_cwd = repo_path
        wt_record: dict[str, Any] | None = None
        tmux_session = ""

        if use_worktree and self.worktrees is not None and git_summary(repo_path).get("is_git"):
            wt_record = self.worktrees.create_worktree(project=project, repo_path=repo_path, item_id=item_id)
            run_cwd = Path(wt_record["path"])
            if shutil.which("tmux"):
                tmux_session = f"hermes-{wt_record['worktree_id']}"
            self.store.update_checklist_item(
                project,
                item_id,
                worktree_path=wt_record["path"],
                branch=wt_record["branch"],
            )

        explicit_agents = None if item["agent"] == "auto" else [item["agent"]]
        turn = self.router.dispatch_turn(
            message=f"Checklist item [{item_id}]: {item['title']}",
            project=project,
            cwd=str(run_cwd),
            explicit_agents=explicit_agents,
            timeout=timeout,
            sender="checklist",
        )

        if on_worktree_ready is not None and wt_record is not None:
            on_worktree_ready(run_cwd, item)

        commands = check_commands if check_commands is not None else self.project_checks.get(project, [])
        if wt_record is not None and self.worktrees is not None and commands:
            wt_checked = self.worktrees.inspect_and_check(wt_record["worktree_id"], check_commands=commands)
            check_evidence = wt_checked["check_evidence"]
        else:
            check_evidence = run_trusted_checks(run_cwd, commands)

        # Core invariant: step moves to `verified` ONLY when agent turn succeeded AND trusted checks passed.
        verified = bool(turn.get("ok")) and bool(check_evidence.get("passed"))
        final_status = "verified" if verified else "failed"
        evidence_payload = {
            "turn_ok": bool(turn.get("ok")),
            "agents": turn.get("agents", []),
            "trace_id": turn.get("trace_id", ""),
            "worktree_id": wt_record["worktree_id"] if wt_record else "",
            "branch": wt_record["branch"] if wt_record else "",
            "tmux_session": tmux_session,
            "trusted_checks": check_evidence,
        }
        updated = self.store.update_checklist_item(
            project,
            item_id,
            status=final_status,
            last_result=turn.get("summary", ""),
            evidence=evidence_payload,
        )
        self.store.append_audit(
            event_type="checklist_item_executed",
            actor="hermes",
            project=project,
            node_id=item["node_id"],
            details={
                "item_id": item_id,
                "status": final_status,
                "checks_passed": bool(check_evidence.get("passed")),
                "worktree_id": wt_record["worktree_id"] if wt_record else "",
            },
        )
        return {
            "item": updated,
            "turn": turn,
            "worktree": wt_record,
            "checks": check_evidence,
            "verified": verified,
        }

    def run_next(
        self,
        project: str,
        *,
        repo_path: Path,
        timeout: int = 120,
        use_worktree: bool = True,
        check_commands: list[list[str]] | None = None,
    ) -> dict[str, Any] | None:
        items = self.store.list_checklist(project)
        pending = next((i for i in items if i["status"] == "pending"), None)
        if not pending:
            return None
        return self.run_item(
            project,
            pending["id"],
            repo_path=repo_path,
            timeout=timeout,
            use_worktree=use_worktree,
            check_commands=check_commands,
        )

    def run_parallel(
        self,
        project: str,
        *,
        repo_path: Path,
        item_ids: list[str] | None = None,
        max_workers: int = 3,
        timeout: int = 120,
        check_commands: list[list[str]] | None = None,
        on_worktree_ready: Callable[[Path, dict[str, Any]], None] | None = None,
    ) -> dict[str, Any]:
        """Run checklist items in conflict-free parallel waves, each item in its own isolated git worktree."""
        from hermes.dag_planner import plan_conflict_free_waves

        all_items = self.store.list_checklist(project)
        if item_ids:
            targets = [i for i in all_items if i["id"] in set(item_ids)]
        else:
            targets = [i for i in all_items if i["status"] == "pending"]
        if not targets:
            return {"project": project, "ran": 0, "verified": 0, "failed": 0, "waves": [], "results": []}

        plan = plan_conflict_free_waves(
            [{"id": i["id"], "title": i["title"], "agent": i["agent"]} for i in targets],
            repo_path=repo_path,
        )
        results: list[dict[str, Any]] = []
        for wave in plan["waves"]:
            workers = max(1, min(max_workers, len(wave), 5))
            with concurrent.futures.ThreadPoolExecutor(max_workers=workers) as pool:
                futures = [
                    pool.submit(
                        self.run_item,
                        project,
                        tid,
                        repo_path=repo_path,
                        timeout=timeout,
                        use_worktree=True,
                        check_commands=check_commands,
                        on_worktree_ready=on_worktree_ready,
                    )
                    for tid in wave
                ]
                for fut in concurrent.futures.as_completed(futures):
                    results.append(fut.result())

        verified_count = sum(1 for r in results if r["verified"])
        return {
            "project": project,
            "ran": len(results),
            "verified": verified_count,
            "failed": len(results) - verified_count,
            "waves": plan["waves"],
            "results": results,
        }
