"""Build the delivery controller from `config/pmo.json`, and run one heartbeat from the command line.

    python -m hermes.pmo tick PROJECT --root ~/Projects --db ~/.overseer/hermes.sqlite
"""

from __future__ import annotations

import argparse
import json
import os
import platform
import sys
from pathlib import Path
from typing import Any

from hermes.controller import DeliveryController
from hermes.heartbeat import HeartbeatScheduler
from hermes.ops_brief import build_brief
from hermes.policy import PolicyEngine
from hermes.providers import AgentProvider, SubscriptionCLIProvider
from hermes.run_log import RunLog
from hermes.storage import HermesStore
from hermes.tracker import AsanaTracker, RelayTracker, WorkTracker
from hermes.worktree import WorktreeManager

CONFIG = Path(__file__).resolve().parent.parent / "config" / "pmo.json"


def load_config(path: str | Path | None = None) -> dict[str, Any] | None:
    file = Path(path or os.environ.get("HERMES_PMO_CONFIG") or CONFIG)
    return json.loads(file.read_text(encoding="utf-8")) if file.is_file() else None


def make_tracker(cfg: dict[str, Any], clock: Any = None) -> WorkTracker:
    if cfg["tracker"] == "asana":
        return AsanaTracker(cfg["project_id"])
    if cfg["tracker"] == "relay":
        return RelayTracker(cfg["project_id"], Path(cfg["relay_folder"]).expanduser(), clock=clock)
    raise ValueError(f"unknown tracker '{cfg['tracker']}'")


def make_agents(cfg: dict[str, Any]) -> dict[str, AgentProvider]:
    return {
        name: SubscriptionCLIProvider(name=name, binary=a["binary"], base_args=a["execute_args"], plan_args=a["review_args"], max_output_chars=20000)
        for name, a in cfg["agents"].items()
    }


def make_controller(cfg: dict[str, Any], *, store: HermesStore, policy: PolicyEngine, worktrees: WorktreeManager, evidence_root: Path,
                    tracker: WorkTracker | None = None, agents: dict[str, AgentProvider] | None = None, notify_fn: Any = None, clock: Any = None) -> DeliveryController:
    checks = {n: {**c, "argv": [sys.executable if part == "{python}" else part for part in c["argv"]]} for n, c in cfg["checks"].items()}
    return DeliveryController(
        store=store, policy=policy, tracker=tracker or make_tracker(cfg, clock), worktrees=worktrees, providers=agents or make_agents(cfg),
        workstreams=cfg["workstreams"], checks=checks, evidence_root=evidence_root, families={n: a.get("family", n) for n, a in cfg["agents"].items()},
        owner=cfg.get("owner") or platform.node() or "hermes", notify_fn=notify_fn, clock=clock, timeouts=cfg.get("timeouts"),
        commit_trailers=cfg.get("commit_trailers", ""), links=cfg.get("links"),
        standing_approval=cfg.get("standing_approval"), acceptance_folder=cfg.get("acceptance_folder", ""),
        run_log=RunLog(evidence_root.parent / "run-ledger.sqlite", watches=cfg.get("run_watches"), clock=clock),
    )


def main() -> None:
    parser = argparse.ArgumentParser(description="Run one PMO heartbeat, show the brief, cancel or retry a task, resume standing approval, or record and show runs")
    parser.add_argument("command", choices=["tick", "brief", "cancel", "retry", "resume", "runs"])
    parser.add_argument("target", nargs="?", default="", help="project for tick and resume, task ID for cancel and retry")
    parser.add_argument("--root", default=os.environ.get("ALLOWED_PROJECT_ROOTS", str(Path.home() / "Projects")))
    parser.add_argument("--db", default=os.environ.get("HERMES_DB_PATH", str(Path.home() / ".overseer" / "hermes.sqlite")))
    parser.add_argument("--config", default=None)
    args = parser.parse_args()
    cfg = load_config(args.config)
    if cfg is None:
        sys.exit("No PMO config. Copy config/pmo.example.json to config/pmo.json and fill it in.")
    store = HermesStore(args.db)
    home = Path(args.db).resolve().parent
    policy = PolicyEngine(allowed_roots=[args.root])
    alerts: list[str] = []

    def show(key: str, payload: dict[str, Any]) -> bool:
        if store.record_notification_once(key, "cli", payload):
            alerts.append(payload["message"])
        return True

    c = make_controller(cfg, store=store, policy=policy, worktrees=WorktreeManager(store=store, worktree_root=home / "worktrees"),
                        evidence_root=home / "evidence", notify_fn=show)
    if args.command == "tick":
        agents = list(c.providers.values())
        beat = HeartbeatScheduler(store=store, policy=policy, worker_provider=agents[0], reviewer_provider=agents[1], scheduler_enabled=True, delivery=c)
        beat.set_project_enabled(args.target, True)
        out: Any = beat.tick(args.target, device="cli", repo_path=Path(args.root).expanduser() / args.target)
    elif args.command == "brief":
        out = build_brief(c)
    elif args.command == "runs":
        out = {"read": c.run_log.observe(), "runs": c.run_log.report(sorted(set(c.workstreams.values())))}
    else:
        out = getattr(c, args.command)(args.target, actor="operator") or {"error": "nothing by that name"}
    print(json.dumps({"result": out, "alerts": alerts}, indent=2))


if __name__ == "__main__":
    main()
