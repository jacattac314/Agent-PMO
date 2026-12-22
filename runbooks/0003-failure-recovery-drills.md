# Runbook 0003: Failure-Recovery Drills

- **Owner / Track:** `pmo` | `hermes`
- **Target Host:** Local CI / Mac Studio staging environment
- **Last Verified:** 2026-12-21 (automated suite `tests/test_failure_drills.py`, 6/6 drills passing)

## Purpose

Continuously prove Hermes's five verification gates ([docs/architecture.md](../docs/architecture.md)) under fault conditions: denied/expired approvals, mid-run disconnects, duplicate dispatches, quota exhaustion, hub crashes, and ambiguous timeouts.

## Automated Execution

Run all six failure-recovery drills locally or in CI with zero live billing:

```bash
python3 -m unittest tests/test_failure_drills.py -v
```

## Drill Matrix

| Drill | Fault Injected | Required Behavior | Automated Verification |
| :--- | :--- | :--- | :--- |
| **1. Denied / Expired Approval** | Operator denies or approval TTL elapses before dispatch | Zero dispatch events on worker (`side_effect_counter == 0`); job transitions to `denied` or `expired` | `test_drill_1_denied_or_expired_approval_produces_zero_dispatch` |
| **2. Node Disconnect & Reconnect** | Worker unreachable during turn & sensitive jobs; short-TTL approval expires while offline | Offline jobs remain `queued` (never silently switched to hub); on reconnect `flush_queued_for_node()` rejects expired job and dispatches only valid job | `test_drill_2_offline_node_disconnect_queues_and_revalidates_on_reconnect` |
| **3. Duplicate Dispatch ID** | Same `idempotency_key` / `job_id` submitted twice to hub and directly replayed to worker | Side effect executes exactly once (`side_effect_counter == 1`); replay returns `idempotent_replay: true` | `test_drill_3_duplicate_dispatch_id_never_causes_second_side_effect` |
| **4. Quota Exhaustion & Restart** | Primary provider (`claude`) returns HTTP 429 / limit marker; hub store reopens | Exhaustion persists in SQLite `quota_state`, fails over to `local`/backup, and logs hash-chained audit entry | `test_drill_4_quota_exhaustion_survives_restart_and_fails_over` |
| **5. Mid-Run Hub Restart** | Hub terminates while job state is `running` | `recover_on_startup()` marks job `interrupted`; Heartbeat emits one blocker alert and performs zero blind replays | `test_drill_5_mid_run_restart_recovers_without_blind_replay` |
| **6. Timeout & Empty Evidence** | Agent times out (`exit 124`) or exits `0` with blank output | Always fails closed (`status: failed`); never produces a verified summary | `test_drill_6_timeout_and_empty_evidence_never_become_success` |

## Manual Live Drill Checklist (Mac Studio + MacBook)

1. Take an online SQLite backup (`store.backup_to(...)`) before injecting faults.
2. Disconnect the MacBook from Tailscale, submit a scoped job, confirm `queued` in the iPhone PWA, reconnect Tailscale, and run `POST /nodes/macbook/flush`.
3. Verify `GET /audit/verify` returns `{"ok": true}` after every drill.
