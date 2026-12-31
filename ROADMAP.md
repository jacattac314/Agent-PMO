# Roadmap

[Back to the overview](README.md)

Tracks: `hermes` (control plane), `tri-chat` (multi-agent channel), `voice` (local speech input), `pmo` (docs, decisions, operations).

## Now

- [ ] `[hermes]` **Fix the default in `hermes verify`:** without `--base` it compares a commit with itself, so it cannot see weakened tests or new secrets (`verify.default-base` in the [project memory](AGENTS.md))
- [ ] `[hermes]` **Release 2.2.0:** `hermes console`, with approve and discard on `/ops` ([PR #29](https://github.com/jacattac314/Agent-PMO/pull/29), waiting for the owner)
- [ ] `[pmo]` Decide how `STATE.json` and `MEMORY.md` get rebuilt after a merge that only adds records. Until then such a merge turns `main` red (`memory.records-only-merge`)
- [ ] `[hermes]` Confirm that the ontology file should exist beside SQLite, and which one counts when they disagree (`ontology.store`)
- [ ] `[hermes]` **Remote Control MVP:** phone and laptop control of every machine through Claude Code Remote Control and SSH on the tailnet ([ADR 0009](adrs/0009-remote-control-as-mvp-control-path.md), [runbook 0006](runbooks/0006-remote-control-mvp.md))
- [ ] `[hermes]` Review 1 week of `hermes-digest` Heartbeat pilot runs (`local_first=1`, escalation rate, `ntfy` alerts)
- [ ] `[pmo]` Walk through [runbooks 0001–0004](runbooks/README.md) end-to-end and record `Last Verified` dates

## Next

- [ ] `[hermes]` **Port Mission Control to `hermes/`:** `/home`, Goal Clarify and Enter-to-Launch (`/goals/clarify`, `/goals/runs`), the cross-project queue (`/heartbeat/queue`), Hold-to-Comment steering (`/projects/{project}/steer`) and proposal Approve & Merge. These run today in the private `hermes_v2` app on the Mac Studio; the UI and the snapshot are kept for porting (see [One Hermes](docs/one-hermes.md))
- [ ] `[hermes]` **Zero-friction onboarding and Worktree Live Preview** in `hermes/`, with `watchfiles` SSE auto-reload (built in the private `hermes_v2` app)
- [ ] `[voice]` Install `mlx-audio` (`parakeet-mlx`), benchmark latency vs `whisper.cpp` on Mac Studio & MacBook, and wire the mic button in `/home`
- [x] `[hermes]` Parse explicit `dependencies` and file overlaps (`hermes/dag_planner.py`) so parallel worktrees never touch the same file
- [x] `[hermes]` Worktree OS sandboxing (`srt`/Seatbelt), offline pre-merge secret scanning (`kingfisher`/`betterleaks`), `git merge-tree` preflight, and policy-gated MCP gateway (`hermes/mcp_hub.py`)
- [x] `[hermes]` **One Hermes:** the execution controller now lives at `hermes/execution`; older copies are listed in [One Hermes](docs/one-hermes.md)
- [x] `[pmo]` Worker-node bootstrap and token-rotation runbook for the MacBook ([runbook 0002](runbooks/0002-worker-node-bootstrap.md))

## Later

- [x] `[hermes]` Lightweight local tracing, W3C `traceparent` hub-to-worker propagation, and loopback OTLP export for `otel-desktop-viewer` ([shortlist](docs/tooling.md))
- [x] `[hermes]` Shared Rego v1 policy bundle (`config/policy/hermes.rego`) with in-process `regopy` evaluator (`hermes/opa_policy.py`)
- [ ] `[hermes]` Hardware rollout of `HERMES_SANDBOX_MODE=strict`, `py_webauthn` Face ID Passkey approvals, and `litestream` LaunchAgent WAL backup
- [ ] `[pmo]` Failure-recovery drills: node disconnect, quota exhaustion, mid-run restart (DBOS SQLite live drill)
- [ ] `[voice]` Benchmark `mlx-audio` (`parakeet-mlx`) vs `whisper.cpp`; push-to-talk vs wake word on desktop

## Done

### Control plane

- [x] FastAPI control plane (`:8765`, private Tailscale Serve on `:8443`) with an installable chat PWA
- [x] Project-root sandboxing (`ALLOWED_PROJECT_ROOTS`) and path-traversal rejection
- [x] HttpOnly session, Bearer and Tailscale auth; `Origin` CSRF checks; sandboxed `/preview/` with CSP
- [x] SQLite WAL persistence with restart recovery and online backups; Server-Sent Events for live updates
- [x] Isolated git worktree per change with **Approve & Merge** / **Discard**

### Agents and checklists

- [x] Multi-agent routing (`@mentions`, `@all`, `@auto`, keywords) with staged `coordinate` and `parallel` modes and limit-based failover
- [x] Per-project checklists with evidence-backed verification and operator-configured check commands
- [x] Heartbeat pilot (opt-in): planning, approval holds, checkpoints, stall recovery, two-fix stop, single notification
- [x] Worker daemon (`node_agent.py`, `:8766`) with constant-time Bearer auth, hub health probing, and `node_id` turn forwarding from `/chat/send`
- [x] Mobile alerts via `ntfy` (`NTFY_TOPIC_URL`) alongside macOS banners and optional iMessage
- [x] SQLite FTS5 full-text search across transcripts and checklists (`GET /search`)
- [x] Parallel checklist execution in isolated git worktrees with optional `tmux` sessions (`POST /projects/{project_name}/checklist/run-parallel`)
- [x] Local-first Voice endpoint (`POST /chat/voice` via `voice.py` / `mlx-whisper` adapter)
- [x] Apple-meets-Linear Mission Control (`/home`) with Emerald Heartbeat hero, cross-project drag-and-drop, and 1-tap `Approve & Merge`
- [x] Goal Clarify → Enter-to-Launch (`POST /goals/clarify`, `POST /goals/launch`)
- [x] Qwen3 30B (`qwen3:30b` on `:11434`) local-first Attempt 1 with hosted escalation on Attempt 2+
- [x] Standalone `hermes` CLI (`init`, `run`, `verify`, `packet`, `lineage`, `status`) that works on any Git repository without the hub ([ADR 0010](adrs/0010-one-way-layers-and-standalone-cli.md))
- [x] Execution attempts are fenced: no duplicate dispatch, and a task is verified only together with its evidence and the reviewed commit ([PR #27](https://github.com/jacattac314/Agent-PMO/pull/27))
- [x] Live `/ops` console and ontology lineage, which work without Asana ([PR #28](https://github.com/jacattac314/Agent-PMO/pull/28))
- [x] 5-stage Debate decision engine (blind proposals, cross-exam, 5-criteria ranking, 2-round cap, single expandable verdict)

### Quality

- [x] One-way layers in `hermes/`, enforced in CI ([ADR 0010](adrs/0010-one-way-layers-and-standalone-cli.md))
- [x] `hermes-verify` GitHub Action: the original tests must pass, and changed lines are scanned for secrets
- [x] `hermes/` pytest suite in CI; the private `hermes_v2` app reports pytest 102/102 and Playwright gates across phone and desktop, light and dark, XSS sanitization

### PMO

- [x] Repository structure, architecture case study and example run
- [x] ADRs 0001–0004 and runbooks 0001–0004 (hub ops & recovery drills verified 2026-12-22)
- [x] GitHub branch protection on `main` + `v0.3.0` release tag
