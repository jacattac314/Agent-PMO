"""Local loopback-only health dashboard (127.0.0.1) showing actual verified Hermes controller execution status."""
from __future__ import annotations

import html
import json
import time
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from typing import Any

from .agents import discover_available_agents
from .db import ControllerDB


def build_health_snapshot(db: ControllerDB) -> dict[str, Any]:
    counts = db.summary_counts()
    ctrl = db.get_controller_state()
    now = time.time()
    hb_age = round(now - float(ctrl["heartbeat_at"]), 1) if ctrl and ctrl.get("heartbeat_at") else None
    tasks = db.list_tasks(limit=25)
    executions = db.list_executions(limit=20)
    correctives = db.list_corrective_actions(status="pending")
    radar = db.list_radar_items(limit=10)
    return {
        "controller": {
            "status": ctrl["status"] if ctrl else "not_started",
            "pid": ctrl["pid"] if ctrl else None,
            "heartbeat_age_s": hb_age,
            "note": ctrl["note"] if ctrl else "",
        },
        "counts": counts,
        "agents": discover_available_agents(),
        "tasks": tasks,
        "recent_executions": executions,
        "pending_corrective_actions": correctives,
        "radar_items": radar,
        "db_path": str(db.db_path),
    }


def render_dashboard_html(snapshot: dict[str, Any]) -> str:
    ctrl = snapshot["controller"]
    counts = snapshot["counts"]
    by_status = counts.get("tasks_by_status") or {}

    def esc(val: Any) -> str:
        return html.escape(str(val if val is not None else ""))

    task_rows = []
    for t in snapshot.get("tasks") or []:
        commit = (t.get("verified_commit") or "")[:8] or "—"
        task_rows.append(
            "<tr>"
            f"<td><code>{esc(t['id'])}</code></td>"
            f"<td><span class='badge {esc(t['status'])}'>{esc(t['status'])}</span></td>"
            f"<td>{esc(t['project_name'])}</td>"
            f"<td>{esc(t['title'])}</td>"
            f"<td>{esc(t['attempt_count'])} (corr {esc(t['corrective_attempts'])}/{esc(t['max_corrective_attempts'])})</td>"
            f"<td><code>{esc(commit)}</code></td>"
            "</tr>"
        )

    exec_rows = []
    for ex in snapshot.get("recent_executions") or []:
        gate = "PASS" if ex.get("evidence_gate_passed") else "FAIL"
        files = ", ".join(ex.get("changed_files") or [])[:60] or "none"
        version = (ex.get("dispatch_context") or {}).get("configuration_sha256", "")[:12] or "unknown"
        trace_cnt = len(ex.get("trace_events") or [])
        test_info = ex.get("test_summary") or "—"
        if trace_cnt:
            test_info = f"{test_info} · {trace_cnt} trace evt(s)"
        exec_rows.append(
            "<tr>"
            f"<td><code>{esc(ex['run_id'])}</code></td>"
            f"<td><code>{esc(ex['task_id'])}</code></td>"
            f"<td>@{esc(ex['agent'])}<br><code>{esc(version)}</code></td>"
            f"<td>{esc(ex['strategy'])}</td>"
            f"<td><span class='badge {esc(ex['status'])}'>{esc(ex['status'])}</span></td>"
            f"<td>{esc(gate)}</td>"
            f"<td>{esc(files)}</td>"
            f"<td>{esc(test_info)}</td>"
            "</tr>"
        )

    agent_pills = []
    for name, info in (snapshot.get("agents") or {}).items():
        cls = "verified" if info.get("available") else "failed"
        agent_pills.append(f"<span class='badge {cls}'>@{esc(name)}: {'ready' if info.get('available') else 'unavailable'}</span>")

    return f"""<!doctype html>
<html lang="en">
<head>
  <meta charset="utf-8" />
  <meta name="viewport" content="width=device-width,initial-scale=1" />
  <meta http-equiv="refresh" content="15" />
  <title>Hermes Execution Controller — Local Health</title>
  <style>
    :root {{ color-scheme: dark; }}
    body {{ margin: 0; background: #000; color: #f5f5f7; font: 14px/1.45 -apple-system, BlinkMacSystemFont, sans-serif; padding: 24px; }}
    .wrap {{ max-width: 1120px; margin: 0 auto; display: flex; flex-direction: column; gap: 18px; }}
    h1 {{ margin: 0; font-size: 22px; letter-spacing: -0.02em; }}
    .sub {{ color: #8e8e93; font-size: 13px; }}
    .grid {{ display: grid; grid-template-columns: repeat(auto-fit, minmax(150px, 1fr)); gap: 12px; }}
    .card {{ background: #1c1c1e; border: 0.5px solid rgba(255,255,255,0.12); border-radius: 16px; padding: 14px 16px; }}
    .num {{ font-size: 26px; font-weight: 700; font-variant-numeric: tabular-nums; }}
    .lbl {{ color: #8e8e93; font-size: 12px; }}
    table {{ width: 100%; border-collapse: collapse; font-size: 12.5px; }}
    th, td {{ text-align: left; padding: 8px 10px; border-bottom: 0.5px solid rgba(255,255,255,0.08); }}
    th {{ color: #8e8e93; font-weight: 600; }}
    code {{ font-family: "SF Mono", Menlo, monospace; font-size: 12px; color: #64d2ff; }}
    .badge {{ display: inline-block; padding: 2px 8px; border-radius: 999px; font-size: 11px; font-weight: 700; text-transform: uppercase; background: #2c2c2e; color: #d1d1d6; }}
    .badge.verified {{ background: rgba(48,209,88,0.18); color: #30d158; }}
    .badge.running, .badge.queued {{ background: rgba(10,132,255,0.2); color: #0a84ff; }}
    .badge.approval_required, .badge.stalled {{ background: rgba(255,159,10,0.2); color: #ff9f0a; }}
    .badge.failed, .badge.escalated {{ background: rgba(255,69,58,0.2); color: #ff453a; }}
    .pills {{ display: flex; flex-wrap: wrap; gap: 8px; margin-top: 8px; }}
  </style>
</head>
<body>
  <div class="wrap">
    <div>
      <h1>Hermes Autonomous Execution Controller</h1>
      <div class="sub">Loopback-only live health · Status: <strong>{esc(ctrl['status'])}</strong> · Heartbeat age: {esc(ctrl['heartbeat_age_s'] if ctrl['heartbeat_age_s'] is not None else 'n/a')}s · {esc(ctrl['note'])}</div>
      <div class="pills">{''.join(agent_pills)}</div>
    </div>

    <div class="grid">
      <div class="card"><div class="num">{esc(by_status.get('verified', 0))}</div><div class="lbl">Verified Tasks</div></div>
      <div class="card"><div class="num">{esc(by_status.get('queued', 0))}</div><div class="lbl">Queued</div></div>
      <div class="card"><div class="num">{esc(by_status.get('running', 0))}</div><div class="lbl">Running</div></div>
      <div class="card"><div class="num">{esc(by_status.get('escalated', 0))}</div><div class="lbl">Escalated</div></div>
      <div class="card"><div class="num">{esc(by_status.get('approval_required', 0))}</div><div class="lbl">Approval Required</div></div>
      <div class="card"><div class="num">{esc(counts.get('executions_verified', 0))}/{esc(counts.get('executions_total', 0))}</div><div class="lbl">Evidence Gate Passes</div></div>
    </div>

    <div class="card">
      <strong>Task Queue</strong>
      <table>
        <thead><tr><th>ID</th><th>Status</th><th>Project</th><th>Title</th><th>Attempts</th><th>Verified Commit</th></tr></thead>
        <tbody>{''.join(task_rows) or '<tr><td colspan="6" class="sub">No tasks persisted yet.</td></tr>'}</tbody>
      </table>
    </div>

    <div class="card">
      <strong>Recent Executions &amp; Evidence Gate</strong>
      <table>
        <thead><tr><th>Run</th><th>Task</th><th>Agent / config</th><th>Strategy</th><th>Status</th><th>Evidence</th><th>Files</th><th>Tests</th></tr></thead>
        <tbody>{''.join(exec_rows) or '<tr><td colspan="8" class="sub">No executions recorded yet.</td></tr>'}</tbody>
      </table>
    </div>
  </div>
</body>
</html>"""


def create_dashboard_server(db: ControllerDB, *, host: str = "127.0.0.1", port: int = 8788) -> ThreadingHTTPServer:
    if host not in ("127.0.0.1", "localhost"):
        raise ValueError("Health dashboard must bind strictly to loopback (127.0.0.1).")

    class Handler(BaseHTTPRequestHandler):
        def log_message(self, format: str, *args: Any) -> None:  # noqa: A002
            return

        def do_GET(self) -> None:  # noqa: N802
            snap = build_health_snapshot(db)
            if self.path.startswith("/api/status"):
                body = json.dumps(snap, indent=2).encode("utf-8")
                self.send_response(200)
                self.send_header("Content-Type", "application/json; charset=utf-8")
                self.send_header("Cache-Control", "no-store")
                self.send_header("Content-Length", str(len(body)))
                self.end_headers()
                self.wfile.write(body)
                return

            body = render_dashboard_html(snap).encode("utf-8")
            self.send_response(200)
            self.send_header("Content-Type", "text/html; charset=utf-8")
            self.send_header("Cache-Control", "no-store")
            self.send_header("Content-Length", str(len(body)))
            self.end_headers()
            self.wfile.write(body)

    return ThreadingHTTPServer((host, port), Handler)
