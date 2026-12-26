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

## Quick setup on a Mac

Use a separate copy of the repository, so Hermes never works in a folder you are editing.

```bash
mkdir -p ~/HermesPMO && cd ~/HermesPMO
git clone https://github.com/jacattac314/Agent-PMO.git && cd Agent-PMO
python3 -m venv .venv && .venv/bin/pip install fastapi uvicorn httpx
.venv/bin/python -m hermes.connect
```

It asks for the Asana project link, a token (hidden as you type), the workstream, and an optional pull request link and iMessage address. It then checks that Asana and both agents answer, saves the settings in `~/.hermes-pmo` for your user only, turns on standing approval for `assurance/` and `tests/`, and starts the hub on port 8790. It needs Python 3.10 or later.

Open `http://127.0.0.1:8790/ops` and enter the key shown by `.venv/bin/python -m hermes.connect key`. Use `status` to see whether it is running and `stop` to stop it.

## Manual procedure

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

   If the agent changes or deletes existing tests, Hermes also runs the original ones on its code, and they must pass. A task that is meant to change what those tests expect will therefore come back to you.

4. Read the contract, then write your own name after `Approved by:`. Only a person may do this. Hermes will not start the task before then. It rejects known agent names, but it cannot tell who typed the line, so limit who can edit the project.

   To skip this step for safe work, add a `standing_approval` grant to the config. It covers a task only when the task is reversible, stays inside the granted folders, deletes nothing and has a check the agent cannot edit. Leave `Approved by:` empty for those tasks. Write `no` there to hold one.

   Each committed `acceptance/<name>_check.py` is available to tasks as `[check:<name>]`, and no task may change that folder. Write the check before the task, and have a person merge it.

5. Run one heartbeat by hand:

   ```bash
   python3 -m hermes.pmo tick <project-folder>
   python3 -m hermes.pmo brief
   ```

6. When that works, turn on the scheduler as described in Runbook 0004.

## How often Hermes works

The hub reads the task list every five minutes. Set `check_seconds` in the config to change that; the minimum is 60. Reading the list starts no agent. When a task finishes, the next ready one starts at once. Hermes still runs one task at a time in each project, and approvals and daily limits still apply.

## When an agent runs out

If an agent reaches its usage limit, Hermes keeps what it wrote and gives it to the next available agent. If only the review is missing, Hermes runs the checks again and asks another reviewer, without rebuilding the work.

- An agent never reviews a change it worked on. With two agents, the task therefore waits until the first one is available again, and then continues. A third agent lets it carry on at once.
- Hermes starts the task again if the project or the task changed in the meantime.

## Recording runs

Each heartbeat saves Hermes's finished attempts in `run-ledger.sqlite`, next to the hub's database. No setup is needed.

To count an outside hourly automation as well, add a `run_watches` entry to the config, as in `config/pmo.example.json`. A private repository also needs `HERMES_GITHUB_READONLY_TOKEN` in the hub's private environment. The hub then judges each whole hour from GitHub, one hour after it ends:

| Outcome | What GitHub showed |
| :--- | :--- |
| `verified` | A new commit by that author that changes product code (not only tests, settings or documents), every named check passed on it, and another account approved that exact commit |
| `failed` | A named check did not pass on the hour's last commit |
| `unverified` | Anything else, including no commit. GitHub cannot show whether the automation ran |

An hour is judged once and never changed, so an approval that comes later does not count. An approval from the commit author's own account never counts. If GitHub cannot be read, nothing is recorded and the next heartbeat tries again, up to seven days back. This does not check the whole definition of a good run, such as checkpoints.

Show the results with `python3 -m hermes.pmo runs`, or `.venv/bin/python -m hermes.connect runs` after the quick setup.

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

Stop a task with `python3 -m hermes.pmo cancel <task-id>`. Allow another round with `python3 -m hermes.pmo retry <task-id>`. After two tasks in a row need a decision, standing approval pauses. Fix the cause, then run `python3 -m hermes.pmo resume <project-folder>`.

For a hub started by the quick setup, use `.venv/bin/python -m hermes.connect` with `cancel <task-id>`, `retry <task-id>` or `resume` instead.

## Rollback

Set `HERMES_HEARTBEAT_SCHEDULER_ENABLED=0` and restart the hub. Remove `config/pmo.json` to disconnect Asana. Merges need approval, so the project's own branch is unchanged.
