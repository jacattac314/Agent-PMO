# Runbook 0004: Heartbeat Pilot Operations

- **Owner / Track:** `hermes`
- **Target Host(s):** Mac Studio (hub)
- **Last Verified:** not yet; walk through once and set the date

## Purpose

Safely enable, monitor, and halt the opt-in hourly **Heartbeat** scheduler (`heartbeat.py`) for a single pilot project.

## Prerequisites

- Hub healthy (`GET /hermes/readiness` passing).
- Pilot project has explicit operator-configured check commands (`project_checks.py`) and clean git status.
- Mobile notification channel (`ntfy` via `NTFY_TOPIC_URL`, or macOS/iMessage) tested via `POST /chat/notify`.

## Procedure

### Enable for One Pilot Project

1. Confirm `HERMES_HEARTBEAT_SCHEDULER_ENABLED=1` in local `.env` (never committed).
2. Enable Heartbeat **only** for the chosen pilot project; leave all other projects disabled.
3. Restart the hub with `./start.sh` and confirm the scheduler status in logs / `/chat/health`.

### Monitor During Pilot

- Verify each hourly tick:
  - Plans before dispatching.
  - Auto-runs only low-risk steps; pauses risky actions for explicit operator approval.
  - Respects the pilot cap (one executing task, at most two agents: one worker + one read-only reviewer).
  - Stops after two failed fixes without weakening tests.
  - Emits one notification on verified completion or new blocker, and stays silent when idle.

### Emergency Halt

1. Set `HERMES_HEARTBEAT_SCHEDULER_ENABLED=0` in `.env` and restart `./start.sh` (or disable Heartbeat on the pilot project).
2. Any pending worktree changes remain isolated for manual **Approve & Merge** or **Discard**.

## Verification

- After 1 week of pilot runs, review checkpoint logs, approval holds, and notification volume before expanding to additional projects.

## Rollback / Recovery

| Symptom | Action |
| --- | --- |
| Repeated notifications on unchanged blocker | Halt the scheduler (`HERMES_HEARTBEAT_SCHEDULER_ENABLED=0`), inspect the last checkpoint, and resolve or discard the stalled item. |
| Two-fix stop triggered | Review the failing check evidence in the PWA; fix manually or refine the checklist item before re-enabling. |
