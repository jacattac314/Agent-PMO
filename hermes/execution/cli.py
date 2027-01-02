"""Terminal CLI for starting, stopping, ticking, inspecting status, ingesting Radar/Exodus, and serving local health."""
from __future__ import annotations

import argparse
import json
import os
import signal
import sys
from pathlib import Path

from .controller import HermesExecutionController
from .dashboard import build_health_snapshot, create_dashboard_server
from .db import ControllerDB
from .intakes import ingest_radar_finding, sync_project_exodus_tasks


def format_status_text(snap: dict) -> str:
    ctrl = snap["controller"]
    counts = snap["counts"]
    by_status = counts.get("tasks_by_status") or {}
    hb = f"{ctrl['heartbeat_age_s']}s ago" if ctrl.get("heartbeat_age_s") is not None else "never"
    lines = [
        "=== Hermes Autonomous Execution Controller ===",
        f"Controller : {ctrl['status']} (pid={ctrl['pid'] or 'none'}, heartbeat={hb})",
        f"Database   : {snap['db_path']}",
        (
            "Tasks      : "
            f"total={counts['tasks_total']} | verified={by_status.get('verified', 0)} | "
            f"queued={by_status.get('queued', 0)} | running={by_status.get('running', 0)} | "
            f"escalated={by_status.get('escalated', 0)} | approval_required={by_status.get('approval_required', 0)}"
        ),
        f"Evidence   : {counts['executions_verified']}/{counts['executions_total']} runs passed Evidence Gate",
        f"Corrective : {counts['pending_corrective_actions']} pending | Radar items: {counts['radar_items']}",
        "Agents     : " + ", ".join(
            f"@{k}({'ready' if v.get('available') else 'off'})" for k, v in (snap.get("agents") or {}).items()
        ),
    ]
    tasks = snap.get("tasks") or []
    if tasks:
        lines.append("\nRecent Tasks:")
        for t in tasks[:10]:
            sha = (t.get("verified_commit") or "")[:8] or "-"
            lines.append(
                f"  - [{t['status'].upper():17}] {t['id']} | {t['project_name']} | "
                f"attempts={t['attempt_count']} corr={t['corrective_attempts']}/{t['max_corrective_attempts']} "
                f"commit={sha} | {t['title'][:72]}"
            )
            if t.get("next_corrective_action"):
                lines.append(f"      next: {t['next_corrective_action'][:110]}")
    return "\n".join(lines)


def main(argv: list[str] | None = None) -> int:
    common = argparse.ArgumentParser(add_help=False)
    common.add_argument(
        "--db",
        default=argparse.SUPPRESS,
        help="Override SQLite database path (or set HERMES_CONTROLLER_DB)",
    )
    parser = argparse.ArgumentParser(prog="hermes-controller", description="Hermes Autonomous Execution Controller CLI")
    parser.add_argument("--db", default=None, help="Override SQLite database path (or set HERMES_CONTROLLER_DB)")
    sub = parser.add_subparsers(dest="cmd", required=True)

    p_status = sub.add_parser("status", parents=[common], help="Show live controller, queue, evidence, and agent health")
    p_status.add_argument("--json", action="store_true", help="Emit JSON snapshot")

    p_run = sub.add_parser("inspect-run", parents=[common], help="Inspect one durable execution record")
    p_run.add_argument("run_id")

    p_tick = sub.add_parser("tick", parents=[common], help="Run watchdog sweep and execute one bounded AEIL cycle")
    p_tick.add_argument("--task-id", default=None, help="Optional specific task ID to execute")

    p_start = sub.add_parser("start", parents=[common], help="Run controller in foreground (stop with Ctrl+C or `stop` command)")
    p_start.add_argument("--poll", type=float, default=15.0, help="Seconds between foreground polls")
    p_start.add_argument("--max-ticks", type=int, default=None, help="Optional max ticks before clean exit")

    sub.add_parser("stop", parents=[common], help="Send SIGTERM to a running foreground controller recorded in SQLite")

    p_dash = sub.add_parser("dashboard", parents=[common], help="Serve loopback-only local health dashboard (127.0.0.1)")
    p_dash.add_argument("--port", type=int, default=8788)

    p_sub = sub.add_parser("submit", parents=[common], help="Submit a new engineering task to the SQLite queue")
    p_sub.add_argument("--project", required=True)
    p_sub.add_argument("--repo", required=True)
    p_sub.add_argument("--title", required=True)
    p_sub.add_argument("--description", default="")
    p_sub.add_argument("--criteria", default="Functional code change, passing tests, verified commit, independent review")
    p_sub.add_argument("--test-cmd", default="")
    p_sub.add_argument("--agent", default="auto")
    p_sub.add_argument("--reviewer", default="independent", help="Independent reviewer (independent, claude, codex, antigravity)")
    p_sub.add_argument("--priority", type=int, default=100)

    p_rad = sub.add_parser("radar", parents=[common], help="Ingest a Technology Intelligence Radar finding")
    p_rad.add_argument("--topic", required=True)
    p_rad.add_argument("--summary", required=True)
    p_rad.add_argument("--url", default="")
    p_rad.add_argument("--relevance", default="medium")
    p_rad.add_argument("--action", default="")
    p_rad.add_argument("--repo", default=None)
    p_rad.add_argument("--project", default="Agent-PMO")
    p_rad.add_argument("--test-cmd", default="")
    p_rad.add_argument("--create-task", action="store_true")

    p_exo = sub.add_parser("exodus-sync", parents=[common], help="Read-only intake of engineering tasks from Project Exodus PROJECT_STATUS.json")
    p_exo.add_argument("--status-file", default=None)
    p_exo.add_argument("--repo", default=None)
    p_exo.add_argument("--test-cmd", default="")
    p_exo.add_argument("--max-tasks", type=int, default=3)

    args = parser.parse_args(argv)
    db = ControllerDB(args.db)

    if args.cmd == "status":
        snap = build_health_snapshot(db)
        print(json.dumps(snap, indent=2) if args.json else format_status_text(snap))
        return 0

    if args.cmd == "inspect-run":
        run = db.get_execution(args.run_id)
        if run is None:
            print(json.dumps({"error": "unknown run"}), file=sys.stderr)
            return 1
        keys = ("run_id", "task_id", "attempt_no", "agent", "strategy", "status",
                "dispatch_context", "started_at", "finished_at", "commit_sha",
                "test_exit_code", "test_count", "reviewer", "review_commit",
                "evidence_gate_passed")
        print(json.dumps({key: run[key] for key in keys}, indent=2))
        return 0

    if args.cmd == "tick":
        ctrl = HermesExecutionController(db)
        res = ctrl.run_once(task_id=args.task_id)
        print(json.dumps({"status": res["status"], "task": res.get("task"), "watchdog": res["watchdog"], "readiness": res.get("readiness")}, indent=2, default=str))
        return 0

    if args.cmd == "start":
        ctrl = HermesExecutionController(db)
        signal.signal(signal.SIGTERM, lambda *_: ctrl.request_stop())
        signal.signal(signal.SIGINT, lambda *_: ctrl.request_stop())
        ctrl.run_loop(poll_seconds=args.poll, max_ticks=args.max_ticks)
        return 0

    if args.cmd == "stop":
        state = db.get_controller_state()
        if not state or not state.get("pid") or state.get("status") == "stopped":
            print("Controller is not currently running.")
            return 0
        pid = int(state["pid"])
        try:
            os.kill(pid, signal.SIGTERM)
            print(f"Sent SIGTERM to Hermes controller (pid={pid}).")
        except ProcessLookupError:
            db.record_controller_heartbeat(status="stopped", pid=pid, note="Marked stopped (process not running)")
            print(f"Controller pid={pid} was not active; marked stopped in SQLite.")
        return 0

    if args.cmd == "dashboard":
        srv = create_dashboard_server(db, host="127.0.0.1", port=args.port)
        print(f"Hermes local health dashboard listening on http://127.0.0.1:{args.port}/ (Ctrl+C to stop)")
        try:
            srv.serve_forever()
        except KeyboardInterrupt:
            pass
        finally:
            srv.server_close()
        return 0

    if args.cmd == "submit":
        ctrl = HermesExecutionController(db)
        task, created = ctrl.submit_task(
            project_name=args.project,
            repo_path=args.repo,
            title=args.title,
            description=args.description,
            acceptance_criteria=args.criteria,
            test_command=args.test_cmd,
            assigned_agent=args.agent,
            reviewer_agent=args.reviewer,
            priority=args.priority,
        )
        print(json.dumps({"created": created, "task": task}, indent=2))
        return 0

    if args.cmd == "radar":
        out = ingest_radar_finding(
            db,
            topic=args.topic,
            summary=args.summary,
            source_url=args.url,
            relevance=args.relevance,
            recommended_action=args.action,
            repo_path=args.repo,
            project_name=args.project,
            test_command=args.test_cmd,
            create_task=args.create_task,
        )
        print(json.dumps(out, indent=2))
        return 0

    if args.cmd == "exodus-sync":
        out = sync_project_exodus_tasks(
            db,
            status_file=args.status_file,
            repo_path=args.repo,
            test_command=args.test_cmd,
            max_tasks=args.max_tasks,
        )
        print(json.dumps(out, indent=2))
        return 0

    return 1


if __name__ == "__main__":
    sys.exit(main())
