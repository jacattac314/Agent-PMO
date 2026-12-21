# Roadmap

[Back to the overview](README.md)

Tracks: `hermes` (control plane), `tri-chat` (multi-agent channel), `voice` (local speech input), `pmo` (docs, decisions, operations).

## Now

- [ ] `[hermes]` Route a turn to a chosen worker: add a `node_id` selector to `/chat/send` that forwards to `node_agent.py`
- [ ] `[hermes]` Deliver mobile alerts through self-hosted `ntfy` (`NTFY_TOPIC_URL`) alongside macOS banners
- [ ] `[hermes]` Enable the hourly heartbeat for one pilot project and review a week of runs

## Next

- [ ] `[hermes]` Run several checklist items in parallel, each in its own worktree and `tmux` session
- [ ] `[tri-chat]` Search transcripts and checklists with SQLite FTS5 (optional semantic index)
- [ ] `[voice]` Prototype `POST /chat/voice` with `mlx-whisper` → `dispatch_turn()` ([spec](docs/voice-cli.md))
- [ ] `[pmo]` Worker-node bootstrap and token-rotation runbook for the MacBook

## Later

- [ ] `[hermes]` Lightweight tracing and metrics: latency, exit codes, quota failovers ([shortlist](docs/tooling.md))
- [ ] `[hermes]` Shared policy across hub and workers (evaluate Open Policy Agent)
- [ ] `[pmo]` Failure-recovery drills: node disconnect, quota exhaustion, mid-run restart
- [ ] `[voice]` Benchmark `mlx-whisper` vs `whisper.cpp`; push-to-talk vs wake word on desktop

## Done

**Control plane**
- [x] FastAPI control plane (`:8765`, private Tailscale Serve on `:8443`) with an installable chat PWA
- [x] Project-root sandboxing (`ALLOWED_PROJECT_ROOTS`) and path-traversal rejection
- [x] HttpOnly session, Bearer and Tailscale auth; `Origin` CSRF checks; sandboxed `/preview/` with CSP
- [x] SQLite WAL persistence with restart recovery and online backups; Server-Sent Events for live updates
- [x] Isolated git worktree per change with **Approve & Merge** / **Discard**

**Agents and checklists**
- [x] Multi-agent routing (`@mentions`, `@all`, `@auto`, keywords) with staged `coordinate` and `parallel` modes and limit-based failover
- [x] Per-project checklists with evidence-backed verification and operator-configured check commands
- [x] Heartbeat pilot (opt-in): planning, approval holds, checkpoints, stall recovery, two-fix stop, single notification
- [x] Worker daemon (`node_agent.py`, `:8766`) with constant-time Bearer auth and hub health probing

**Quality**
- [x] pytest suite (61/61) and 13 Playwright gates across phone and desktop, light and dark, XSS sanitization

**PMO**
- [x] Repository structure, architecture case study and example run
- [x] ADRs 0001–0004 and the hub operations runbook
