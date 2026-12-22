# Roadmap

[Back to the overview](README.md)

Tracks: `hermes` (control plane & workers), `tri-chat` (multi-agent channel & memory), `voice` (local speech input), `aeil` (quality gate & assurance), `pmo` (docs, decisions, operations).

## Now — Physical Hardware Activation & Live Verification

Everything in the software roadmap below is implemented and verified in automated CI tests (`31/31` passing in `tests/`). The active `Now` queue is activating and verifying these features on physical devices:

- [ ] `[pmo]` Walk through and date-stamp [Runbook 0001](runbooks/0001-hub-operations.md) on the Mac Studio hub
- [ ] `[hermes]` Bootstrap physical MacBook (macOS) and Surface (Windows) workers over Tailscale and verify live `node_id` forwarding ([Runbook 0002](runbooks/0002-worker-bootstrap-and-token-rotation.md))
- [ ] `[hermes]` Configure self-hosted `ntfy` (`NTFY_TOPIC_URL`), enable the hourly Heartbeat for one pilot project, and review 1 week of live runs ([Runbook 0004](runbooks/0004-heartbeat-pilot-and-ntfy-rollout.md))
- [ ] `[voice]` Run `VoicePipeline.benchmark()` with real voice clips on Apple Silicon (`mlx-whisper` vs. `whisper.cpp`) and pick one default engine ([docs/voice-cli.md](docs/voice-cli.md))
- [ ] `[hermes]` Verify live Antigravity CLI contracts, auth, quotas, and sandbox enforcement on an approved worker before flipping `live_enabled=True` ([docs/architecture/HERMES-SYSTEM.md](docs/architecture/HERMES-SYSTEM.md))
- [ ] `[aeil]` Activate Mac Studio `launchd` and authenticated private GitHub evidence-repo push for domain AEIL jobs

## Later — Scale & Optional Enhancements

- [ ] `[hermes]` Evaluate external Open Policy Agent (OPA) Rego bundles behind the existing `PolicyEngine.external_evaluator` hook once rule count outgrows Python allowlists
- [ ] `[hermes]` Benchmark DBOS Python durable workflows against the SQLite WAL + idempotency baseline if multi-day workflows require it ([docs/tooling.md](docs/tooling.md))
- [ ] `[tri-chat]` Optional local semantic/embedding index alongside SQLite FTS5 full-text search
- [ ] `[voice]` Optional local TTS playback and desktop wake-word evaluation (only if push-to-talk + false-trigger rates justify it)

## Done — Built & Verified in Automated CI (`31/31` Tests)

**Control plane & gateway (`hermes/`)**
- [x] FastAPI control plane (`:8765`, private Tailscale Serve `:8443`) with XSS-safe mobile/desktop PWA and SSE `/chat/events`
- [x] Project-root sandboxing (`ALLOWED_PROJECT_ROOTS`) and path-traversal rejection
- [x] HttpOnly signed session cookies, constant-time Bearer auth, `Origin` CSRF checks, sandboxed `/preview/` with CSP, and automatic secret/path redaction (`hermes/redaction.py`)
- [x] SQLite WAL persistence with crash restart recovery (`running -> interrupted`), online backups, and tamper-evident SHA-256 hash-chained `audit_log`
- [x] Hub-to-worker `node_id` forwarding on `POST /chat/send`, offline job queueing, and reconnect scope/approval revalidation (`POST /nodes/{node_id}/flush`)
- [x] Cross-platform worker daemon (`hermes/worker.py`, `:8766`) supporting MacBook (macOS), Surface (Windows), and Linux with local `PolicyEngine` defense-in-depth and `job_id` idempotency
- [x] Self-hosted `ntfy` mobile push alerts (`NTFY_TOPIC_URL`) alongside macOS banners/iMessage and cross-platform deduplication

**Multi-agent workforce, memory, voice & GitHub**
- [x] Vendor-neutral `AgentProvider` interface, subscription-first `clean_env()` API key stripping, 3-stage `coordinate` / `parallel` routing, and SQLite-persisted quota failover
- [x] Optional fail-closed Antigravity subprocess adapter (`hermes/antigravity_adapter.py`) passing all 8 mocked P0 contract gates (`live_verified=False`)
- [x] Per-project checklists with trusted check commands and **parallel isolated git worktree execution** (`POST .../checklist/run-parallel`) + **Approve & Merge / Discard**
- [x] SQLite FTS5 full-text search across chat transcripts and checklists (`GET /chat/search`)
- [x] Local-first voice pipeline (`POST /chat/voice`, `hermes/voice.py`) with immediate raw audio disposal and `mlx-whisper` vs. `whisper.cpp` WER/latency benchmark harness
- [x] Read-only GitHub PR & CI check inspector (`hermes/github_readonly.py`, `GET /github/pr-status`) with repo allowlist and GET-only enforcement

**AEIL quality gate, governance, observability & drills**
- [x] Unified AEIL Autonomous Quality Gate (`hermes/aeil.py`): `Implement -> Test -> Independent Audit -> Correct -> Retest -> Verify -> Checkpoint` with bounded retries and tamper-checked SHA-256 manifests
- [x] EAC governance layer (`hermes/eac.py`): blind proposals, anchored check evidence, distinct-agent challenge, deterministic verdict
- [x] Opt-in Heartbeat pilot scheduler (`hermes/heartbeat.py`): planning, approval holds, checkpoints, stall recovery, two-fix stop, single alert
- [x] Fail-closed hourly GitHub development assurance gate (`assurance/`)
- [x] Redacted local tracing + OpenTelemetry bridge (`hermes/telemetry.py`, `GET /traces`)
- [x] Automated 6-drill failure-recovery suite (`tests/test_failure_drills.py`) and GitHub Actions CI (`.github/workflows/ci.yml`)

**PMO**
- [x] 7-layer target architecture diagram (`docs/architecture-7-layer.svg`), living v1.2 spec (`docs/architecture/HERMES-SYSTEM.md`), ADRs 0001–0007, and Runbooks 0001–0004
