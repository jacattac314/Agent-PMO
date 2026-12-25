# Roadmap

[Back to the overview](README.md)

Tracks: `hermes` (control plane), `tri-chat` (multi-agent channel), `voice` (local speech input), `pmo` (docs, decisions, operations).

## Now

- [ ] `[pmo]` Complete **Hermes Multi-Agent Knowledge Consolidation** across Claude, Gemini, and ChatGPT on PR #3 (`architecture/antigravity-v1-2`)
- [ ] `[hermes]` Review 1 week of `hermes-digest` Heartbeat pilot runs (`local_first=1`, escalation rate, `ntfy` alerts)
- [ ] `[pmo]` Walk through [runbooks 0001–0004](runbooks/README.md) end-to-end and record `Last Verified` dates

## Multi-Agent Knowledge Consolidation Roadmap (PR #3)

| Phase | Deliverable | Current State | Acceptance Criteria |
| --- | --- | --- | --- |
| 1 | Shared knowledge repository (`AGENTS.md`, `MEMORY.md`, `STATE.json`, `DECISIONS.md`, `RESEARCH.md`, `HANDOFF.md`, `FAILURES.md`, `evidence/`) | **Implemented (pending independent review)** | All three models retrieve identical project state |
| 2 | Conversation consolidation | **In progress (Gemini complete; Claude & ChatGPT pending)** | Existing discoveries imported with provenance and no private data leaks |
| 3 | Knowledge synchronization | **Implemented & locally tested** | New findings become retrievable via `STATE.json` and SQLite store |
| 4 | Conflict resolution | **Implemented & locally tested** | Contradictory claims detected automatically and preserved for evidence-backed resolution |
| 5 | Task coordination | **Implemented & locally tested** | Duplicate active work prevented via atomic SQLite task ownership leases and checkpoints |
| 6 | Shared MCP memory (`assurance/knowledge_mcp.py`) | **Implemented & locally tested (live client wiring pending)** | All three agents query the same SQLite knowledge service over MCP |
| 7 | Autonomous improvement | **Proposed** | Hermes coordinates the AEIL + EAC cycle independently with verified evidence |

## Next

- [x] `[hermes]` **Zero-friction onboarding:** auto-scaffold new projects + auto-detect `pytest`/`npm test` checks on `/goals/launch`
- [x] `[hermes]` **Worktree Live Preview:** serve `/preview/{project}/?proposal_id=...` directly inside `/home` with SSE auto-reload
- [x] `[hermes]` **Hold-to-Comment steering:** 450ms touch-and-hold / right-click on Live Preview or tasks drops a pinned `(x, y, selector, comment)` that dispatches a targeted worktree fix (`POST /projects/{project}/steer`)
- [x] `[hermes]` **Approval & Steering Inbox + `EmeraldConvergence`:** top Ask/Voice bar, live `EmeraldConvergence` loop, commit-pinned `Approve & Merge` gates, collapsible queue drawer, iOS PWA icon/meta tags, and `ios/HermesApp/` SwiftUI shell
- [x] `[hermes]` **Multi-node async/SSE & SQLite WAL durability:** `node_id` forwarding on `/goals/runs`, token-level `on_chunk` streaming, and SQLite WAL persistence for checklists and goal runs
- [ ] `[voice]` Install `mlx-whisper`, benchmark latency on Mac Studio & MacBook, and verify end-to-end mic capture in `/home`
- [x] `[hermes]` Parse explicit `dependencies` in `plan_project_from_spec()` so parallel tasks never touch the same file
- [x] `[pmo]` Worker-node bootstrap and token-rotation runbook for the MacBook ([runbook 0002](runbooks/0002-worker-node-bootstrap.md))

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
- [x] Worker daemon (`node_agent.py`, `:8766`) with constant-time Bearer auth, hub health probing, and `node_id` turn forwarding from `/chat/send`
- [x] Mobile alerts via `ntfy` (`NTFY_TOPIC_URL`) alongside macOS banners and optional iMessage
- [x] SQLite FTS5 full-text search across transcripts and checklists (`GET /search`)
- [x] Parallel checklist execution in isolated git worktrees with optional `tmux` sessions (`POST /projects/{project_name}/checklist/run-parallel`)
- [x] Local-first Voice endpoint (`POST /chat/voice` via `voice.py` / `mlx-whisper` adapter)
- [x] Apple-meets-Linear Mission Control (`/home`) with Emerald Heartbeat hero, cross-project drag-and-drop, and 1-tap `Approve & Merge`
- [x] Goal Clarify → Enter-to-Launch (`POST /goals/clarify`, `POST /goals/launch`)
- [x] Qwen3 30B (`qwen3:30b` on `:11434`) local-first Attempt 1 with hosted escalation on Attempt 2+
- [x] 5-stage Debate decision engine (blind proposals, cross-exam, 5-criteria ranking, 2-round cap, single expandable verdict)

**Quality**
- [x] pytest suite (102/102) and Playwright gates across phone and desktop, light and dark, XSS sanitization

**PMO**
- [x] Repository structure, architecture case study and example run
- [x] ADRs 0001–0004 and runbooks 0001–0004 (hub ops & recovery drills verified 2026-12-22)
- [x] GitHub branch protection on `main` + `v0.3.0` release tag
