"""The operations brief: one row per workstream, and one digest a day at 08:00 Central.

A status is what the evidence supports. Without evidence from Hermes itself, the row says what the record reports and
marks it as reported, and one good run never turns a workstream NOMINAL.
"""

from __future__ import annotations

import datetime as dt
from typing import Any

from hermes.contract import split_notes
from hermes.controller import CENTRAL, DeliveryController

STATUSES = ("NO-GO", "CAUTION", "UNCONFIRMED", "STANDBY", "NOMINAL")
STALE = dt.timedelta(hours=24)


def reported_status(section: str, notes: str = "") -> str:
    """The status a person gave the workstream through its section. Its notes decide when the section names several."""
    head = section.upper()
    named = [s for s in STATUSES if s in head]
    written = notes.upper().partition("STATUS:")[2].strip()
    if len(named) > 1:
        return next((s for s in named if written.startswith(s)), named[0])
    return next((s for s in STATUSES if head.startswith(s)), "UNCONFIRMED")


def _phase(run: dict[str, Any] | None) -> str:
    """What is happening in a running attempt right now, read from what it has already recorded."""
    if not run or run["state"] != "running" or not run["commit_sha"]:
        return "build"
    return "review" if "checks" in (run["result"] or {}) else "check"


def _row(c: DeliveryController, stream: dict[str, Any], held: list[dict[str, str]]) -> dict[str, Any]:
    tasks = {a["task_id"]: a for a in c.records.assignments() if a["workstream_id"] == stream["id"]}
    reported = reported_status(stream["section"], stream["notes"])
    status, source, remedy, active = reported, "reported in Asana", "", False
    phase, attempt = "", 0
    by_state: dict[str, list[dict[str, Any]]] = {}
    for a in tasks.values():
        by_state.setdefault(a["state"], []).append(a)
    waiting = [h for h in held if h["workstream_id"] == stream["id"]]
    asks = [h for h in waiting if "approval" in h["reason"]]
    if by_state.get("escalated"):
        a = by_state["escalated"][0]
        status, source, remedy = "NO-GO", "measured by Hermes", a["next_action"] or a["blocker"]
    elif by_state.get("running"):
        a = by_state["running"][0]
        active, source = True, "measured by Hermes"
        runs = c.records.runs(a["task_id"], a["contract_hash"], a["round"])
        phase, attempt = _phase(runs[-1] if runs else None), len(runs)
        status = "CAUTION" if any(r["state"] == "failed" for r in runs) else status
        remedy = f"{a['agent']} is working on: {a['title']}"
    elif by_state.get("verified"):
        status, source, remedy = "CAUTION", "measured by Hermes", "Verified. Waiting for Asana to confirm the saved result."
    elif by_state.get("claiming"):
        remedy = "Waiting for Asana to confirm the assignment."
    elif asks:
        # Waiting for a person must not hide a worse status.
        if reported not in ("NO-GO", "CAUTION"):
            status = "STANDBY"
        remedy = f"Approve or decline: {asks[0]['title']}"
    elif by_state.get("delivered"):
        a = by_state["delivered"][0]
        # A verified fix is progress, not proof that the workstream is healthy.
        status, source = ("CAUTION" if reported == "NO-GO" else reported), "measured by Hermes"
        remedy = "Merge the verified branch, then measure the next runs." if c._unmerged(a) else "Measure the next runs."
    elif waiting:
        remedy = f"{waiting[0]['title']}: {waiting[0]['reason']}"
    else:
        human = " ".join(split_notes(stream["notes"])[0].split())
        after = human.split("Next:", 1)[1] if "Next:" in human else human.split(". ", 1)[-1]
        remedy = after.split("http")[0].split("Evidence:")[0].strip()[:220] or "Define a deliverable with acceptance criteria."
    links = {d["id"]: d for d in stream["deliverables"]}
    details = []
    for a in sorted(tasks.values(), key=lambda x: x["updated_at"], reverse=True):
        ev = a["evidence"] or {}
        details.append({
            "task_id": a["task_id"], "title": a["title"], "state": a["state"], "agent": a["agent"], "reviewer": a["reviewer"],
            "blocker": a["blocker"], "updated_at": a["updated_at"], "url": links.get(a["task_id"], {}).get("url", ""),
            "commit_sha": ev.get("commit_sha", ""), "files": ev.get("files", []), "same_vendor_review": ev.get("same_vendor_review", False),
            "checks": [{"name": n, "exit_code": x["exit_code"], "tests_run": x.get("tests_run", 0)} for n, x in (ev.get("checks") or {}).items()],
            "outstanding": ev.get("outstanding", []), "criteria": (ev.get("review") or {}).get("criteria", {}),
            "attempts": [{"run_id": r["run_id"], "attempt": r["attempt"], "state": r["state"], "agent": r["agent"], "cause": r["cause"].split("\n")[0][:300]}
                         for r in c.records.runs(a["task_id"])],
            "unsaved_writes": sum(o["status"] != "saved" for o in c.records.outbox(a["task_id"])),
        })
    return {"id": stream["id"], "name": stream["name"].split(" — ")[0], "status": status, "source": source, "remediation": remedy, "active": active, "phase": phase, "attempt": attempt,
            "asana_url": stream["url"], "evidence_url": c.links.get(c.workstreams.get(stream["id"], ""), ""), "held": waiting, "deliverables": details}


def build_brief(c: DeliveryController) -> dict[str, Any]:
    backlog, saved_at = c.records.cached("backlog")
    held = [h for p in set(c.workstreams.values()) for h in (c.records.cached(f"held:{p}")[0] or [])]
    rows = [_row(c, s, held) for s in backlog or []]
    rows.sort(key=lambda r: (STATUSES.index(r["status"]), r["name"]))
    fresh = bool(saved_at) and c.clock() - dt.datetime.fromisoformat(saved_at.replace("Z", "+00:00")) <= STALE
    if not fresh:
        for r in rows:
            if not r["active"] and r["source"] == "reported in Asana":
                r["status"], r["source"] = "UNCONFIRMED", "Asana has not been read in the last 24 hours"
    return {"rows": rows, "record_read_at": saved_at, "record_fresh": fresh,
            "runs": c.run_log.report(sorted(set(c.workstreams.values()))) if c.run_log else []}


def digest_text(brief: dict[str, Any]) -> str:
    rows = brief["rows"]
    counts = [f"{sum(r['status'] == s for r in rows)} {s}" for s in STATUSES if any(r["status"] == s for r in rows)]
    lines = [", ".join(counts) or "No workstreams have been read from Asana yet."]
    lines += [f"{r['status']} {r['name']}: {r['remediation'][:140]}" for r in rows if r["status"] != "NOMINAL"]
    if rows and not brief["record_fresh"]:
        lines.append(f"Asana was last read {brief['record_read_at']}.")
    return "\n".join(lines)


def send_digest(c: DeliveryController) -> bool:
    """Once a day, on the first heartbeat at or after 08:00 Central. Quiet the rest of the time."""
    now = c.clock().astimezone(CENTRAL)
    if now.hour < 8 or c.notify_fn is None:
        return False
    key = f"pmo-digest:{now.date().isoformat()}"
    return bool(c.notify_fn(key, {"type": "digest", "title": "Hermes 08:00 brief", "message": digest_text(build_brief(c))}))
