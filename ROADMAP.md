# Roadmap

[Back to the overview](README.md)

Tracks: `hermes` (control plane), `tri-chat` (multi-agent channel), `voice` (local speech input), `pmo` (docs, decisions, operations).

## Now

- [ ] `[hermes]` Review 1 week of `hermes-digest` Heartbeat pilot runs (`local_first=1`, escalation rate, `ntfy` alerts)
- [ ] `[pmo]` Walk through [runbooks 0001–0004](runbooks/README.md) end-to-end and record `Last Verified` dates

## Next

- [ ] `[hermes]` **Zero-friction onboarding:** auto-scaffold new projects + auto-detect `pytest`/`npm test`/`mise` checks on `/goals/launch`
- [ ] `[hermes]` **Worktree Live Preview:** serve `/preview/{project}/?proposal_id=...` directly inside `/home` with `watchfiles` SSE auto-reload
- [ ] `[hermes]` **Hold-to-Comment steering:** 450ms touch-and-hold / right-click on Live Preview or tasks drops a pinned `(x, y, selector, comment)` (`@medv/finder`) that dispatches a targeted worktree fix (`POST /projects/{project}/steer`)
- [ ] `[voice]` Install `mlx-audio` (`parakeet-mlx`), benchmark latency vs `whisper.cpp` on Mac Studio & MacBook, and wire mic button in `/home`
- [x] `[hermes]` Parse explicit `dependencies` and file overlaps (`hermes/dag_planner.py`) so parallel worktrees never touch the same file
- [x] `[hermes]` Worktree OS sandboxing (`srt`/Seatbelt), offline pre-merge secret scanning (`kingfisher`/`betterleaks`), `git merge-tree` preflight, and policy-gated MCP gateway (`hermes/mcp_hub.py`)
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
- [x] 5-stage Debate decision engine (blind proposals, cross-exam, 5-criteria ranking, 2-round cap, single expandable verdict)

### Quality

- [x] pytest suite (91/91) and Playwright gates across phone and desktop, light and dark, XSS sanitization

### PMO

- [x] Repository structure, architecture case study and example run
- [x] ADRs 0001–0004 and runbooks 0001–0004 (hub ops & recovery drills verified 2026-12-22)
- [x] GitHub branch protection on `main` + `v0.3.0` release tag
