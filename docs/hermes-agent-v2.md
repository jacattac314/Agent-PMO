# Hermes Agent v2.1 Specification

[Back to the overview](../README.md)

- **Status:** Active (`v2.1.0`) — reference control plane, cross-platform worker, AEIL quality gate, and CI test suite (`31/31` tests) live in `hermes/` and `assurance/`; private hardware deployment runs on Mac Studio (`overseer/hermes_v2/`).
- **Related:** [architecture](architecture.md) · [v1.2 system architecture](architecture/HERMES-SYSTEM.md) · [example run](walkthrough.md) · [ADRs](../adrs/README.md) · [runbooks](../runbooks/README.md)

## Overview

Hermes Agent v2.1 is the local-first central orchestrator and HTTP control plane running on Mac Studio (`127.0.0.1:8765`, exposed privately over Tailscale Serve on `:8443`). Hermes routes requests across subscription-first CLIs, optional OpenAI-compatible/Antigravity adapters, and local Apple Silicon model servers (Ollama / LM Studio); forwards turns and scoped jobs to MacBook and Surface workers (`:8766`); enforces deterministic policy outside the model; runs parallel isolated git worktree checklists and the AEIL quality gate; persists durable SQLite WAL + FTS5 + hash-chained audit state; and serves an installable PWA for iPhone, Mac, and Surface operators.

## Architecture & Modules

| Module | Responsibility |
| :--- | :--- |
| `hermes/hub.py`, `hermes/static/index.html` | FastAPI `2.1.0` hub control plane (`:8765`), installable XSS-safe PWA, SSE `/chat/events`, sandboxed `/preview/` with strict CSP, and 12-point `/hermes/readiness` audit (`hermes/readiness.py`). |
| `hermes/worker.py`, `hermes/dispatcher.py` | Cross-platform worker daemon (`:8766`, macOS/Windows/Linux) with constant-time Bearer auth, local policy gate re-evaluation, idempotent `job_id` execution, hub `node_id` forwarding, offline queueing, and reconnect revalidation (`POST /nodes/{node_id}/flush`). |
| `hermes/policy.py`, `hermes/security.py`, `hermes/redaction.py` | Shared deterministic policy gate outside the model (fail-closed, `ALLOWED_PROJECT_ROOTS` traversal guard, approval binding/expiry, optional OPA hook), HttpOnly HMAC session cookies, CSRF `Origin` checks, and secret/path scrubbing. |
| `hermes/providers.py`, `hermes/antigravity_adapter.py`, `hermes/router.py` | Vendor-neutral `AgentProvider` interface, `clean_env()` API key stripping (ADR 0002), optional fail-closed Antigravity subprocess adapter (`live_verified=False`, 8 mocked P0 contract tests), 3-stage `coordinate` / `parallel` router, and persistent quota failover (`quota_state`). |
| `hermes/worktree.py`, `hermes/checklist.py`, `hermes/heartbeat.py` | Real git worktree isolation with **Approve & Merge / Discard**, parallel checklist execution (`run-parallel`), trusted operator check commands, and opt-in Heartbeat pilot scheduler (checkpoints, stall recovery, two-fix stop, single alert). |
| `hermes/aeil.py`, `hermes/eac.py`, `assurance/` | Unified AEIL quality gate (`Implement -> Test -> Independent Audit -> Correct -> Retest -> Verify -> Checkpoint`) with SHA-256 tamper-evident manifests, EAC blind proposals & independent challenge, and fail-closed hourly GitHub PR assurance (`assurance/`). |
| `hermes/storage.py`, `hermes/telemetry.py`, `hermes/notifications.py`, `hermes/voice.py`, `hermes/github_readonly.py` | SQLite WAL persistence + restart recovery + online backups, FTS5 full-text search, SHA-256 hash-chained `audit_log`, redacted tracing + OpenTelemetry bridge, self-hosted `ntfy` + macOS/Windows notifications, local `POST /chat/voice` (audio discarded immediately), and read-only GitHub PR/CI checks. |

## HTTP Interface Contracts

### Primary Hub (`hermes/hub.py`, `:8765` / Tailscale `:8443`)

| Method & Path | Purpose | Key Parameters / Error Codes |
| :--- | :--- | :--- |
| `GET /`, `GET /chat`, `GET /manifest.webmanifest` | Serve installable PWA (`Cache-Control: no-store`) and manifest | `200` |
| `GET /preview/{artifact_name}` | Sandboxed preview with strict `Content-Security-Policy` | `403` on path traversal |
| `POST /auth/unlock` | Unlock operator HttpOnly session cookie | Body: `token`, `actor?`; `401` on bad token |
| `GET /hermes/readiness`, `GET /hermes/instructions` | Live 12-point readiness audit and permanent instructions | Zero-cost routing + fail-closed policy/env/audit probes |
| `GET /chat/health` | Hub status, `agents`, `allowed_project_roots`, `projects`, `nodes`, `history_count`, `ntfy_configured`, `voice_backend` | `200` |
| `GET /chat/history`, `DELETE /chat/history` | Read or clear channel history and reset persistent quota exhaustion | Query `limit` (`1..500`), `project?` |
| `GET /chat/search` | SQLite FTS5 search across chat transcripts and checklists | Query `q`, `scope` (`all`\|`messages`\|`checklists`), `project?`, `limit?` |
| `GET /chat/events` | Server-Sent Events stream for chat, job, and approval updates | `text/event-stream` |
| `POST /chat/send` | Run turn locally or forward to chosen worker via `node_id` | Body: `message`, `project?`, `node_id?`, `agents?`, `mode`, `timeout`; queues cleanly if worker offline |
| `POST /chat/voice` | Local STT transcription (audio discarded) → `forward_chat_turn()` | Body: `audio_b64`, `content_type`, `project?`, `node_id?`; `400`, `503` |
| `POST /chat/notify` | Deliver redacted, deduplicated alert via `ntfy`, macOS banner/iMessage, or fallback | Body: `message`, `title`, `priority?`, `imessage_to?`, `event_key?` |
| `GET /nodes`, `GET /nodes/{node_id}/health`, `POST /nodes/{node_id}/flush` | List registered nodes (Mac Studio, MacBook, Surface), probe health, and revalidate/flush queued jobs on reconnect | Sends `Bearer <NODE_AUTH_TOKEN>`; `404` for unknown `node_id` |
| `POST /policy/evaluate`, `POST /jobs/submit`, `GET /jobs` | Evaluate deterministic policy, submit idempotent policy-gated jobs, inspect job states | `queued`, `approval_required`, `ready`, `running`, `interrupted`, `verified`, `failed`, `denied`, `expired` |
| `GET /approvals`, `POST /approvals/{id}/approve`, `POST /approvals/{id}/deny` | Inspect and decide bound human approvals (agent actors blocked with `403`, expired blocked) | Revalidates job/action/project/device/payload_hash/expiry before dispatch |
| `GET/POST/PATCH/DELETE /projects/{project}/checklist` | Per-project checklist CRUD + git summary + progress counters | `400`, `403`, `404` |
| `POST /projects/{project}/checklist/run-next`, `.../{item_id}/run`, `.../run-parallel` | Execute one or parallel checklist items in isolated git worktrees with trusted checks | Moves to `verified` only when deterministic checks exit `0` |
| `GET /worktrees`, `POST /worktrees/{id}/merge`, `POST /worktrees/{id}/discard` | Inspect isolated git worktrees and execute approval-gated **Approve & Merge** or **Discard** | `400`, `403`, `404` |
| `GET /aeil/attempts/{job_key}`, `GET/POST /heartbeat/{project}...` | Inspect AEIL attempt checkpoints; opt-in Heartbeat enable/tick | Off by default (`HERMES_HEARTBEAT_SCHEDULER_ENABLED=0`) |
| `GET /github/pr-status` | Read-only PR CI check summary ("What failed on this PR?") for allowlisted repos | Query `repo`, `pr`; `403` for non-allowlisted repos |
| `GET /audit/log`, `GET /audit/verify`, `GET /traces` | Inspect hash-chained audit log, verify SHA-256 chain integrity, and read redacted trace metrics | `p50_ms`, `p95_ms`, `exit_codes`, `failovers` |

### Cross-Platform Worker Daemon (`hermes/worker.py`, `:8766`)

| Method & Path | Purpose | Auth & Contract |
| :--- | :--- | :--- |
| `GET /health` | Worker readiness (`role: "worker-node"`, `node_id`, `platform`, `capabilities`, `agents`, `projects`, `active_jobs`) | Constant-time `Authorization: Bearer <NODE_AUTH_TOKEN>` (`401`/`503`) |
| `POST /chat/send` | Execute `dispatch_turn()` locally on MacBook / Surface worker | Bearer auth + local `PolicyEngine` scope check |
| `POST /jobs/execute` | Idempotent (`job_id`) scoped job execution with local policy + approval revalidation | Duplicate `job_id` returns cached result with zero second side effect |

## Verification Suite

Run the entire automated test and failure-drill suite locally:

```bash
python3 -m unittest discover -s tests -p "test_*.py" -v
```

Remaining hardware-only items (not claimed verified until run on physical machines):
- Live Mac Studio 1-week Heartbeat pilot and live `ntfy` push test on iPhone ([Runbook 0004](../runbooks/0004-heartbeat-pilot-and-ntfy-rollout.md)).
- Physical MacBook and Surface Tailscale worker bootstrap ([Runbook 0002](../runbooks/0002-worker-bootstrap-and-token-rotation.md)).
- Apple Silicon hardware latency/WER comparison of `mlx-whisper` vs. `whisper.cpp` ([voice-cli.md](voice-cli.md)).
- Live authenticated Antigravity CLI contract verification (`live_verified=False` until completed).
