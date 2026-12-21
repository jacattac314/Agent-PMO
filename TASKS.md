# Tasks

Active work tracker across `Agent-PMO` tracks. Tag tasks with `[pmo]`, `[hermes]`, `[tri-chat]`, or `[voice-cli]`.

## In Progress

- [ ] `[pmo]` Populate remaining track specs (`docs/tri-chat.md` from `overseer/bin/tri-chat` + `chat_engine.py`, and `docs/voice-cli.md` STT/TTS picks from upstream Google Doc)
- [ ] `[pmo]` Author ADRs `0002` (subscription-first CLI routing & staged coordination) and `0003` (hub-and-spoke Tailscale node topology) in `adrs/`
- [ ] `[pmo]` Add Mac Studio Hermes startup, test, and recovery runbook (`runbooks/0001-hermes-mac-studio-operations.md`)

## Up Next

- [ ] `[hermes]` Wire `ntfy` push notification delivery (`NTFY_TOPIC_URL`) into `send_notification()` for reliable iPhone alerts
- [ ] `[hermes]` Add explicit worker-node routing (e.g., `node_id` parameter) so `/chat/send` can dispatch turns to `node_agent.py`
- [ ] `[tri-chat]` Add SSE/WebSocket streaming endpoint so staged multi-agent turns stream per-agent progress to the PWA
- [ ] `[voice-cli]` Prototype `POST /chat/voice` with `mlx-whisper` transcription → `dispatch_turn()` on Mac Studio
- [ ] `[hermes]` Draft ADR for control-plane auth & tool approval boundaries (beyond Tailscale network perimeter)

## Backlog

- [ ] `[tri-chat]` Index `history.jsonl` and `checklists.json` into SQLite FTS5 (and optional Qdrant) for cross-project search
- [ ] `[hermes]` Add concurrent checklist execution using isolated Git worktrees / `tmux` sessions
- [ ] `[pmo]` Add MacBook worker node bootstrap & token-rotation runbook in `runbooks/`
- [ ] `[pmo]` Add lightweight observability/tracing spec (latency, exit codes, quota failovers)
- [ ] `[voice-cli]` Benchmark local TTS latency and wake/push-to-talk ergonomics on Mac Studio vs MacBook

## Done

- [x] `[pmo]` Create initial `Agent-PMO` repository and `README.md`
- [x] `[pmo]` Scaffold `docs/`, `adrs/`, `runbooks/`, `ROADMAP.md`, and `TASKS.md`
- [x] `[hermes]` Populate [docs/hermes-agent-v2.md](docs/hermes-agent-v2.md) from `overseer/hermes_v2/` (`app_main.py`, `chat_engine.py`, `checklist.py`, `readiness.py`, `node_agent.py`) and verify HTTP routes & security contracts
