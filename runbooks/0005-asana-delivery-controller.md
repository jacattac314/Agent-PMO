# Runbook 0005: Asana Delivery Controller

- **Owner / Track:** `hermes` | `pmo`
- **Target Host(s):** Mac Studio (hub)
- **Last Verified:** not yet on the Mac; walk through once and set the date

## Purpose

Let Hermes take approved deliverables from one Asana project, delegate them, check the result itself, and save the evidence back to Asana.

## Prerequisites

- [Runbook 0001](0001-hub-operations.md) and [Runbook 0004](0004-heartbeat-pilot-operations.md) completed.
- Two agent CLIs signed in on the hub. One implements and a different one reviews.
- An Asana access token that can edit the project.
- Only one hub per Asana project.

## Procedure

1. Copy `config/pmo.example.json` to `config/pmo.json` and fill in the project ID, workstream task IDs and checks. Git ignores this file; keep it out of commits.
2. Put `ASANA_ACCESS_TOKEN` in the hub's private environment file. Never put it in the config or in Asana. Hermes removes it from the environment it gives to agents.
3. Add a subtask under a workstream. Use these fields in its notes:

   ```text
   Objective: what must exist when this is done
   Acceptance criteria:
   - AC1 [check:suite] a requirement a configured check proves
   - AC2 [review] a requirement the reviewer must confirm with evidence
   Expected evidence: diff, commit, check output, review
   Depends on: none
   Allowed paths: src/example.py, tests/test_example.py
   Minimum tests: 6
   Value: 50
   Risk: reversible
   Deadline: 2026-12-30
   Approved by:
   ```

4. Read the contract, then write your own name after `Approved by:`. Only a person may do this. Hermes will not start the task before then. It rejects known agent names, but it cannot tell who typed the line, so limit who can edit the project.
5. Run one heartbeat by hand:

   ```bash
   python3 -m hermes.pmo tick <project-folder>
   python3 -m hermes.pmo brief
   ```

6. When that works, turn on the scheduler as described in Runbook 0004.

## Verification

- The subtask shows `State: DELIVERED`, a commit and a run ID, plus one evidence comment.
- The commit exists on a `hermes/wt-…` branch and is not merged.
- The workstream task is still open.

## Recovery

| Status | Meaning | Action |
| :--- | :--- | :--- |
| `idle` with `held` items | Nothing may start | Read the reason beside each task |
| `tracker_unreachable` | Asana did not answer | None; queued updates are saved when it returns |
| `tracker_refused` | Asana rejected the token | Replace the token and restart the hub |
| `standby` | No suitable agent, or no usable review | Check agent sign-in and usage limits |
| `escalated` | Attempts ran out | Read the blocker, fix the contract or cause, then run `retry` |

Stop a task with `python3 -m hermes.pmo cancel <task-id>`. Allow another round with `python3 -m hermes.pmo retry <task-id>`.

## Rollback

Set `HERMES_HEARTBEAT_SCHEDULER_ENABLED=0` and restart the hub. Remove `config/pmo.json` to disconnect Asana. Merges need approval, so the project's own branch is unchanged.
