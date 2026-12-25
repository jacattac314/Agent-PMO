# Execution Controller — AEIL Acceptance Evidence

- **Branch:** `feat/hermes-execution-controller`
- **Test Command:** `HERMES_DISABLE_LOCAL_PROBE=1 python3 -m unittest discover -s tests -v`
- **Result:** `Ran 12 tests — OK` (zero external dependencies installed; Python 3 stdlib only)

## Acceptance Matrix

| # | Acceptance Requirement | Test Case | Status |
|---|---|---|---|
| 1 | Submit synthetic engineering task | `test_01_02_03_synthetic_task_modifies_repo_runs_tests_and_verifies_commit` | Verified |
| 2 | Verify agent modifies isolated test repository worktree | `test_01_02_03_synthetic_task_modifies_repo_runs_tests_and_verifies_commit` | Verified |
| 3 | Verify actual regression tests execute and pass | `test_01_02_03_synthetic_task_modifies_repo_runs_tests_and_verifies_commit` | Verified |
| 4 | Deliberately introduce failure -> automatic correction & retest | `test_04_deliberate_failure_triggers_mandatory_corrective_action_and_retest` | Verified |
| 5 | Two distinct corrective attempts before escalation | `test_05_two_distinct_corrective_attempts_then_escalation` | Verified |
| 6 | Simulate stalled agent -> watchdog detects & recovers | `test_06_simulated_stalled_agent_detected_by_watchdog_and_recovered` | Verified |
| 7 | Restart controller -> task persistence & interrupted-run recovery | `test_07_controller_restart_preserves_tasks_and_recovers_interrupted_runs` | Verified |
| 8 | Reject fabricated, missing, doc-only, self-reviewed, or weakened evidence | `test_08_reject_fabricated_missing_doc_only_and_weakened_evidence` | Verified |
| 9 | Duplicate tasks cannot execute concurrently | `test_09_duplicate_tasks_cannot_execute_concurrently` | Verified |
| 10 | Unauthorized actions and out-of-root paths are blocked | `test_10_unauthorized_actions_and_outside_roots_are_blocked` | Verified |
| 11 | Radar intake, read-only Exodus sync, scoped CLI flags, loopback dashboard, status CLI | `test_11_radar_intake_exodus_dispatch_scoped_cli_dashboard_and_status_cli` | Verified |
| 12 | Foreground loop heartbeat, clean stop, and HTML escaping safety | `test_12_foreground_loop_heartbeat_stop_and_html_escaping` | Verified |
| 13 | Antigravity (`agy`) `stream-json` live heartbeats, trace persistence, and `--conversation` retry continuity | `test_13_antigravity_stream_json_live_heartbeat_and_conversation_continuity` | Verified |
| 14 | Antigravity read-only `--mode plan --json-schema` independent auditor (approve, defect retry, fail-closed JSON, non-self-review) | `test_14_antigravity_readonly_plan_json_schema_independent_auditor` | Verified |

## Independent Audit Corrections Caught & Fixed During AEIL

1. **SQLite schema transaction handling (`hermes_controller/db.py`)**: `executescript()` implicitly manages its own transaction; wrapping it in `BEGIN IMMEDIATE ... COMMIT` raised `OperationalError`. Fixed to use `read_conn()`.
2. **Tuple parameter bug in `list_tasks()` (`hermes_controller/db.py`)**: Fixed missing trailing comma in single-parameter SQLite tuple.
3. **Test-runner bytecode noise in worktree diffs (`hermes_controller/worktrees.py`, `hermes_controller/policy.py`)**: Unignored `__pycache__/*.pyc` files written by `python3 -m unittest` caused report-only agents to appear as having modified files. Added `PYTHONDONTWRITEBYTECODE=1` and noise filtering across `inspect_worktree_diff`, `commit_worktree_changes`, and `verify_commit_exists`.
4. **Explicit self-review bypass (`hermes_controller/evidence.py`)**: Passing `reviewer_agent == worker_agent` previously fell back to a generated auditor name. Fixed so only blank/`auto`/`independent` resolves automatically, while explicit self-review is rejected.
5. **CLI `--db` flag ordering (`hermes_controller/cli.py`)**: Added shared parent parser so `./bin/hermes-status --db <path> --json` and `python3 -m hermes_controller --db <path> status --json` both work identically.
6. **Subprocess pipe closure (`hermes_controller/agents.py`)**: Added explicit `finally` pipe closure on `proc.stdout` / `proc.stderr` after catching `ResourceWarning` during live `stream-json` subprocess tests.
