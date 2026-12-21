# Roadmap

Phased delivery plan across all `Agent-PMO` tracks and compute surfaces.

## Phase 0 — PMO & Spec Foundation (Complete)

- [x] Initialize `Agent-PMO` repository structure (`docs/`, `adrs/`, `runbooks/`, `ROADMAP.md`, `TASKS.md`)
- [x] Map active local implementation (`overseer/hermes_v2`, `overseer/bin/tri-chat`) and compute surfaces into `docs/`
- [x] Record foundational ADRs for repo structure, subscription-first multi-agent routing, and hub-and-spoke Tailscale topology
- [x] Publish Mac Studio startup, verification, and recovery runbook

## Phase 1 — Core Runtimes & Operator Surfaces (In Progress)

### Hermes Agent v2
- [x] FastAPI control plane (`:8765`), iMessage-style PWA (`/chat`), and project-root sandboxing (`ALLOWED_PROJECT_ROOTS`)
- [x] Per-project checklist CRUD & step execution engine (`/projects/{name}/checklist/*`)
- [x] Worker node daemon (`node_agent.py` on `:8766`) with Bearer token auth and `/nodes/{id}/health` probing
- [x] Unit & project-checklist E2E pytest suite (`scripts/run_tests.sh`)
- [ ] Remote turn dispatch from primary hub to worker nodes (e.g., `node` selector on `/chat/send`)
- [ ] Reliable mobile push notifications via self-hosted `ntfy` alongside macOS banners

### tri-chat
- [x] Shared JSONL channel history (`~/.overseer/tri-chat/history.jsonl`) across terminal REPL and PWA
- [x] Multi-mention (`@claude`, `@codex`, `@gemini`, `@grok`, `@muse`, `@all`, `@auto`) and keyword auto-routing
- [x] Staged multi-agent coordination (`coordinate` 3-stage handoff vs `parallel` mode) with limit-marker failover
- [ ] Server-Sent Events (SSE) / WebSocket streaming so multi-agent replies appear progressively instead of blocking HTTP calls
- [ ] Searchable transcript & checklist recall via SQLite FTS5 (+ optional Qdrant semantic index)

### Local-First Voice CLI
- [ ] Finalize local STT/TTS pipeline (`mlx-whisper` on Apple Silicon) and latency budget
- [ ] Add `POST /chat/voice` endpoint in Hermes v2 accepting mobile PWA `MediaRecorder` audio
- [ ] Build standalone terminal push-to-talk / wake-word Voice CLI bridging into `tri-chat` / Hermes

## Phase 2 — Cross-Node Integration & Reliability

- [ ] Control-plane authentication & per-surface access policy across Mac Studio, MacBook, and mobile
- [ ] Parallel agent isolation with `tmux` + Git worktrees for concurrent project checklist execution
- [ ] Lightweight execution tracing & evaluation metrics (latency, error rates, failover counts)
- [ ] End-to-end failure-recovery drills (node disconnect, quota exhaustion, mid-run restart)
