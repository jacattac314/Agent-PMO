# Hermes Autonomous Execution Controller

Zero-dependency (Python 3 stdlib) execution control plane that fixes the recurring failure mode where scheduled automations report progress without performing real, verified engineering work.

## What It Solves

1. **Persistent SQLite WAL Queue & Execution History (`hermes_controller/db.py`)**
   - Stores `tasks`, `executions`, `corrective_actions`, `radar_items`, and `controller_state`.
   - Atomic `dedupe_key` and claim locking prevent duplicate tasks from executing concurrently.
2. **Scoped Multi-Agent Execution & Antigravity (`agy`) Integration (`hermes_controller/agents.py`)**
   - Discovers and dispatches to available local `claude`, `codex`, `antigravity` (`agy`), `gemini`, and local Ollama models.
   - Invokes `agy` with `--output-format stream-json --mode accept-edits --sandbox --add-dir <worktree>` so every streamed NDJSON event updates the watchdog heartbeat live and persists structured `trace_events`.
   - Persists `agent_conversation_id` across failed attempts so corrective retries resume with `--conversation <id>` and `--effort high`.
   - Supports read-only independent auditing via `agy --mode plan --sandbox --effort high --output-format json --json-schema <AUDIT_VERDICT_JSON_SCHEMA>` (fail-closed on malformed JSON, self-review across `antigravity`/`agy`/`gemini` family strictly rejected).
   - Enforces non-interactive workspace-scoped flags and explicitly forbids unrestricted bypass flags.
3. **Hard Evidence Gate (`hermes_controller/evidence.py`)**
   - A task can **only** transition to `verified` when all four checks pass against real disk/git state:
     1. Actual functional code changes in an isolated worktree (rejects no-op, cache-only, or doc-only progress claims).
     2. Executed automated tests with exit code `0`, `test_count > 0`, and no weakening below `baseline_test_count`.
     3. Verified git commit SHA (`git cat-file`, ancestry of `base_commit`, clean working tree).
     4. Independent reviewer verdict (explicit self-review where `reviewer == worker` is rejected).
   - Rejects fabricated commit SHAs and fabricated test-pass claims.
4. **Mandatory Corrective-Action Loop (`hermes_controller/controller.py`)**
   - Every failed or stalled attempt records a structured root cause in `corrective_actions`.
   - Before retrying, the controller retrieves pending corrective actions, injects them into the next prompt, and selects a **distinct strategy** (`direct_implementation` -> `root_cause_targeted_fix` -> `alternative_refactor_strategy`).
   - Escalates cleanly after 2 distinct corrective attempts rather than looping indefinitely.
5. **Independent Watchdog & Restart Recovery (`hermes_controller/watchdog.py`)**
   - Detects stale heartbeats and dead worker PIDs, marks runs `stalled`, records mandatory corrective actions, cleans up orphaned worktrees, and re-queues or escalates tasks.
   - `recover_on_restart()` restores interrupted runs on controller restart without losing task state.
6. **Isolated Git Worktrees (`hermes_controller/worktrees.py`)**
   - Each attempt executes in `<repo_parent>/.hermes-controller-worktrees/<repo>-<task>-a<attempt>` on branch `hermes/exec-<task>-a<attempt>`, protecting `main` and preventing conflicting edits.
   - Ignores Python/OS cache artifacts (`__pycache__`, `.pytest_cache`, `.DS_Store`, `*.pyc`).
7. **Policy & Authorization Boundary (`hermes_controller/policy.py`)**
   - Enforces `ALLOWED_PROJECT_ROOTS` and routes unauthorized or irreversible operations (`git push`, `merge to main`, destructive deletes, `sudo`, spending, `launchctl`, package installs, secrets/credential edits) to `approval_required` without dispatching any agent.
8. **Technology Intelligence Radar & Project Exodus Intakes (`hermes_controller/intakes.py`)**
   - `radar`: stores findings in `radar_items` and optionally enqueues scoped engineering tasks.
   - `exodus-sync`: reads `PROJECT_STATUS.json` strictly read-only and enqueues deduplicated defect/next-task engineering items.
9. **Local Loopback Health Dashboard & Terminal Status CLI (`hermes_controller/dashboard.py`, `hermes_controller/cli.py`, `bin/hermes-status`)**
   - Strictly binds to `127.0.0.1` (refuses `0.0.0.0` or non-loopback hosts).
   - Does **not** install any LaunchAgent, cron job, or competing background scheduler.

## Terminal Commands

All commands run from the `Agent-PMO` repository root (override database location with `--db <path>` or `HERMES_CONTROLLER_DB`):

```bash
# 1. Check live controller, queue, evidence gate, and agent health at any time
./bin/hermes-status
./bin/hermes-status --json

# 2. Run one bounded watchdog + AEIL execution tick (no background daemon)
python3 -m hermes_controller tick

# 3. Start controller in foreground (stop with Ctrl+C or `stop` command)
python3 -m hermes_controller start --poll 30

# 4. Stop a running foreground controller cleanly via SIGTERM
python3 -m hermes_controller stop

# 5. Start the loopback-only local health dashboard (http://127.0.0.1:8788/)
python3 -m hermes_controller dashboard --port 8788

# 6. Submit a scoped engineering task (optionally audited by read-only Antigravity)
python3 -m hermes_controller submit \
  --project sample-repo \
  --repo "$HOME/Projects/sample-repo" \
  --title "Fix parser edge case" \
  --agent codex \
  --reviewer antigravity \
  --test-cmd "python3 -m unittest discover -s tests -v"

# 7. Ingest a Technology Intelligence Radar finding
python3 -m hermes_controller radar \
  --topic "SQLite FTS5 indexing" \
  --summary "Local full-text search without external dependencies." \
  --relevance high \
  --action "Add FTS5 search index" \
  --repo "$HOME/Projects/Agent-PMO" \
  --create-task

# 8. Sync read-only engineering tasks from Project Exodus PROJECT_STATUS.json
python3 -m hermes_controller exodus-sync --max-tasks 3
```

## Verification

Run the complete automated acceptance suite (zero external dependencies):

```bash
HERMES_DISABLE_LOCAL_PROBE=1 python3 -m unittest discover -s tests -v
```
