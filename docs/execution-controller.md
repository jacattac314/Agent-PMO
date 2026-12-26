# Hermes Autonomous Execution Controller

Zero-dependency (Python 3 stdlib) execution control plane that fixes the recurring failure mode where scheduled automations report progress without performing real, verified engineering work.

## What It Solves

1. **Persistent SQLite WAL Queue & Execution History (`hermes/execution/db.py`)**
   - Stores `tasks`, `executions`, `corrective_actions`, `radar_items`, and `controller_state`.
   - Atomic `dedupe_key` and claim locking prevent duplicate tasks from executing concurrently.
2. **Scoped Multi-Agent Execution & Antigravity (`agy`) Integration (`hermes/execution/agents.py`)**
   - Discovers and dispatches to available local `claude`, `codex`, `antigravity` (`agy`), `gemini`, and local Ollama models.
   - Invokes `agy` with `--output-format stream-json --mode accept-edits --sandbox --add-dir <worktree>` so every streamed NDJSON event updates the watchdog heartbeat live and persists structured `trace_events`.
   - Persists `agent_conversation_id` across failed attempts so corrective retries resume with `--conversation <id>` and `--effort high`.
   - Supports read-only independent auditing via `agy --mode plan --sandbox --effort high --output-format json --json-schema <AUDIT_VERDICT_JSON_SCHEMA>` (fail-closed on malformed JSON, self-review across `antigravity`/`agy`/`gemini` family strictly rejected).
   - Enforces non-interactive workspace-scoped flags and explicitly forbids unrestricted bypass flags.
   - Keeps every agent in its own copy. See [How agents stay in their copy](#how-agents-stay-in-their-copy).
3. **Hard Evidence Gate (`hermes/execution/evidence.py`)**
   - A task can **only** transition to `verified` when all four checks pass against real disk/git state:
     1. Actual functional code changes in an isolated worktree (rejects no-op, cache-only, or doc-only progress claims).
     2. Executed automated tests with exit code `0`, `test_count > 0`, and no weakening below `baseline_test_count`. If the agent touched any test file, the tests it was given are run again on its code and must pass too.
     3. Verified git commit SHA (`git cat-file`, ancestry of `base_commit`, clean working tree).
     4. Independent reviewer verdict (explicit self-review where `reviewer == worker` is rejected).
   - Rejects fabricated commit SHAs and fabricated test-pass claims.
4. **Mandatory Corrective-Action Loop (`hermes/execution/controller.py`)**
   - Every failed or stalled attempt records a structured root cause in `corrective_actions`.
   - Before retrying, the controller retrieves pending corrective actions, injects them into the next prompt, and selects a **distinct strategy** (`direct_implementation` -> `root_cause_targeted_fix` -> `alternative_refactor_strategy`).
   - Escalates cleanly after 2 distinct corrective attempts rather than looping indefinitely.
5. **Independent Watchdog & Restart Recovery (`hermes/execution/watchdog.py`)**
   - Detects stale heartbeats and dead worker PIDs, marks runs `stalled`, records mandatory corrective actions, cleans up orphaned worktrees, and re-queues or escalates tasks. Each stall uses up one retry.
   - An error inside one attempt is recorded on that task and retried within the same limit, so it does not stop the loop.
   - `recover_on_restart()` restores interrupted runs on controller restart without losing task state.
6. **Isolated Git Worktrees (`hermes/execution/worktrees.py`)**
   - Each attempt executes in `<repo_parent>/.hermes-controller-worktrees/<repo>-<task>-a<attempt>` on branch `hermes/exec-<task>-a<attempt>`, protecting `main` and preventing conflicting edits.
   - Ignores Python/OS cache artifacts (`__pycache__`, `.pytest_cache`, `.DS_Store`, `*.pyc`).
7. **Policy & Authorization Boundary (`hermes/execution/policy.py`)**
   - Enforces `ALLOWED_PROJECT_ROOTS` and routes unauthorized or irreversible operations (`git push`, `merge to main`, destructive deletes, `sudo`, spending, `launchctl`, package installs, secrets/credential edits) to `approval_required` without dispatching any agent.
8. **Technology Intelligence Radar & Project Exodus Intakes (`hermes/execution/intakes.py`)**
   - `radar`: stores findings in `radar_items` and optionally enqueues scoped engineering tasks.
   - `exodus-sync`: reads `PROJECT_STATUS.json` strictly read-only and enqueues deduplicated defect/next-task engineering items.
9. **Local Loopback Health Dashboard & Terminal Status CLI (`hermes/execution/dashboard.py`, `hermes/execution/cli.py`, `bin/hermes-status`)**
   - Strictly binds to `127.0.0.1` (refuses `0.0.0.0` or non-loopback hosts).
   - Does **not** install any LaunchAgent, cron job, or competing background scheduler.

## How agents stay in their copy

| What runs | How it is held |
| :--- | :--- |
| Claude Code | Its own sandbox is on and required. It cannot write outside the copy, reach the network from a command, or read `~/.ssh`, `~/.aws` or `~/.gnupg`. Settings files are ignored, so neither the owner's settings nor files in the copy can switch this off. |
| Codex | Its `workspace-write` sandbox, with no network and no approval requests. The owner's `config.toml` is ignored. |
| Tests | They run in the macOS sandbox or in `srt`, with no network. If neither exists, they do not run and the task fails. `HERMES_SANDBOX_MODE` cannot turn this off. |
| Antigravity and Gemini | Planning and review only. Editing is refused, because nobody has shown that they stay in the copy. |
| Hermes's own Git commands | Hooks and file monitors are off, because an agent could have written them. |

macOS needs nothing extra. Linux needs `bubblewrap`, `socat` and `npm install -g @anthropic-ai/sandbox-runtime`. Ubuntu 26.04 also blocks the sandbox with an AppArmor profile; `.github/actions/agent-sandbox/action.yml` shows how to unload it.

`python3 -m unittest tests.test_agent_confinement -v` attacks the Claude Code and Codex installed on this machine. A local stand-in plays the model, so it uses no account and costs nothing. Run it after updating either program. It was written against Claude Code 2.1.358 and Codex 0.180.0.

Agents can still read most of the Mac's files, and what they read goes to their provider.

## Terminal Commands

All commands run from the `Agent-PMO` repository root (override database location with `--db <path>` or `HERMES_CONTROLLER_DB`):

```bash
# 1. Check live controller, queue, evidence gate, and agent health at any time
./bin/hermes-status
./bin/hermes-status --json

# 2. Run one bounded watchdog + AEIL execution tick (no background daemon)
python3 -m hermes.execution tick

# 3. Start controller in foreground (stop with Ctrl+C or `stop` command)
python3 -m hermes.execution start --poll 30

# 4. Stop a running foreground controller cleanly via SIGTERM
python3 -m hermes.execution stop

# 5. Start the loopback-only local health dashboard (http://127.0.0.1:8788/)
python3 -m hermes.execution dashboard --port 8788

# 6. Submit a scoped engineering task (optionally audited by read-only Antigravity)
python3 -m hermes.execution submit \
  --project sample-repo \
  --repo "$HOME/Projects/sample-repo" \
  --title "Fix parser edge case" \
  --agent codex \
  --reviewer antigravity \
  --test-cmd "python3 -m unittest discover -s tests -v"

# 7. Ingest a Technology Intelligence Radar finding
python3 -m hermes.execution radar \
  --topic "SQLite FTS5 indexing" \
  --summary "Local full-text search without external dependencies." \
  --relevance high \
  --action "Add FTS5 search index" \
  --repo "$HOME/Projects/Agent-PMO" \
  --create-task

# 8. Sync read-only engineering tasks from Project Exodus PROJECT_STATUS.json
python3 -m hermes.execution exodus-sync --max-tasks 3
```

## Verification

Run the complete automated acceptance suite (zero external dependencies):

```bash
HERMES_DISABLE_LOCAL_PROBE=1 python3 -m unittest discover -s tests -v
```
