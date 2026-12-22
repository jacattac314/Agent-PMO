# Hermes Agent v2

[Back to the overview](../README.md)

- **Status:** Active (`v2.0.0`)
- **Implementation:** private, `overseer/hermes_v2/` (`app_main.py`, `chat_engine.py`, `checklist.py`, `readiness.py`, `storage.py`, `events.py`, `security.py`, `heartbeat.py`, `node_agent.py`)
- **Related:** [architecture](architecture.md) · [example run](walkthrough.md) · [ADRs](../adrs/README.md) · [hub runbook](../runbooks/0001-hub-operations.md)

## Overview

Hermes Agent v2 is the local-first central orchestrator and HTTP control plane running on Mac Studio (`127.0.0.1:8765`, exposed privately over Tailscale Serve on `:8443`). Rather than acting as a single chat bot, Hermes routes requests across local subscription CLIs, optional OpenAI-compatible APIs, and local Apple Silicon model servers (Ollama / LM Studio), coordinates multi-agent turns, verifies deliverables, persists shared channel and checklist state, and exposes an iMessage-style PWA for desktop and mobile operators.

## Architecture & Components

- **Control Plane (`app_main.py`):** FastAPI `2.0.0` service started via `start.sh` (`uvicorn app_main:app --host 127.0.0.1 --port 8765`). Serves the standalone PWA (`/`, `/chat`, `/manifest.webmanifest`), chat dispatch & history routes, per-project checklist CRUD/execution routes, node health probes, operating instructions (`/hermes/instructions`), and a live 12-point readiness audit (`/hermes/readiness` via `readiness.py`).
- **Execution Runtime (`chat_engine.py`):**
  - **Agent Roster (`ALL_AGENTS`):** `claude`, `codex`, `gemini` (supports `gemini` CLI and `agy`), `grok`, `muse`, and `local` (auto-probing Ollama on `127.0.0.1:11434` and LM Studio on `127.0.0.1:1234`), plus aliases (`@chatgpt`/`@gpt` → `codex`, `@agy` → `gemini`, `@xai` → `grok`, `@meta` → `muse`, `@ollama`/`@lmstudio` → `local`).
  - **Routing (`route_message`):** Supports explicit single/multi `@mentions`, `@all`, `@auto`, bare name prefixes (`codex: ...`), `explicit_agents`, and keyword-based auto-routing with fallback priority (`claude` → `gemini` → `codex` → `local` → `grok` → `muse`).
  - **3-Stage Coordination (`AGENT_ROLES` & `build_coordination_plan`):**
    - *Stage 1:* `gemini` (multimodal analysis & research), `muse` (creative direction)
    - *Stage 2:* `claude` (complex engineering & architecture), `codex` (implementation, debugging & testing)
    - *Stage 3:* `grok` (current info & alternative perspectives), `local` (private, routine & low-cost processing)
  - **Execution Modes:** `coordinate` (default sequential staged handoff passing prior teammate snippets `[:1500]` and auto-failing over to eligible backup agents when output matches `LIMIT_MARKERS`) and `parallel` (`ThreadPoolExecutor`, up to 5 concurrent workers).
  - **Verification & Consolidation:** `verify_deliverables()` checks non-empty replies and error status; `consolidate_response()` combines multi-agent replies into a single `hermes` message while retaining worker `details`.
- **Per-Project Checklist Engine (`checklist.py`):** Manages per-project task lists (`pending`, `in_progress`, `done`, `failed`), reports Git branch/dirty status, and executes single or next-pending items via `dispatch_turn()`, storing truncated `last_result` (`<= 2000` chars) and progress counters.
- **Memory & State:**
  - `storage.py` — SQLite in WAL mode: multi-thread isolation, restart recovery and online backups. `events.py` streams changes to the PWA over Server-Sent Events (`/chat/events`, `/chat/runs/{id}/stream`).
  - `~/.overseer/tri-chat/history.jsonl` (override: `HERMES_HISTORY_FILE`) — Shared channel transcript with the terminal tri-chat client; injects the last `MAX_CONTEXT_TURNS = 8` turns into prompts and truncates stored entries at `MAX_MSG_CHARS = 4000`.
  - `~/.overseer/tri-chat/checklists.json` (override: `HERMES_CHECKLIST_FILE`) — Project-keyed checklist persistence.
  - `config/hermes_instructions.md` — Permanent Hermes operating instructions exposed at `/hermes/instructions`.
  - `config/nodes.json` — Hub/worker node registry.
  - In-memory `EXHAUSTED` set — Tracks quota/rate-limited agents per process lifetime; cleared on `DELETE /chat/history` or restart.
- **Tooling & Security Controls:**
  - **Workspace Sandboxing:** `ALLOWED_PROJECT_ROOTS` (defaults to `~/Projects`) enforced by `validate_project_path()` and `resolve_project_by_name()`; out-of-root paths or traversal segments return HTTP `403`.
  - **Subscription-First Spending Guardrail:** `clean_env()` strips `ANTHROPIC_API_KEY`, `OPENAI_API_KEY`, `GEMINI_API_KEY`, `GOOGLE_API_KEY`, and `CLAUDE_API_KEY` before launching subscription CLIs to prevent unintended API billing.
  - **Operator Auth:** HttpOnly session cookie (unlocked with an access token), Bearer tokens for programmatic clients, and Tailscale as the network perimeter; state-changing requests are checked against `Origin` to block CSRF.
  - **Change Isolation:** `worktree_sandbox.py` builds each agent change in its own git worktree; the operator chooses **Approve & Merge** or **Discard**. Agent-built previews are served from a sandboxed `/preview/` path with a strict Content Security Policy.
  - **Worker Node Auth:** `node_agent.py` requires `Authorization: Bearer <NODE_AUTH_TOKEN>` (loaded from `.env` or `~/.hermes_node_token`) verified with `hmac.compare_digest`, returning `503` if unconfigured and `401` on invalid/missing tokens.

## HTTP Interface Contracts

Machine-readable specification: [`schemas/openapi.yaml`](../schemas/openapi.yaml) (plus JSON Schemas in [`schemas/`](../schemas/)).

### Primary Hub (`app_main.py`, `:8765` / Tailscale `:8443`)

| Method & Path | Purpose | Key Parameters / Error Codes |
| :--- | :--- | :--- |
| `GET /`, `GET /chat` | Serve iMessage-style PWA (`static/index.html`) | `Cache-Control: no-store` |
| `GET /manifest.webmanifest` | Standalone PWA manifest (`start_url: /chat`) | `application/manifest+json` |
| `GET /hermes/readiness` | Live 12-point readiness audit (`score`, `percent`, `checks`) | Zero-cost routing + live Tailscale/auth checks |
| `GET /hermes/instructions` | Return `config/hermes_instructions.md` | `{"instructions": "..."}` |
| `GET /chat/health` | Hub status, `agents`, `allowed_project_roots`, `projects`, `nodes`, `history_count` | `node_auth_configured` boolean |
| `GET /chat/history` | Read recent shared transcript | Query `limit` (`1..500`, default `100`) |
| `DELETE /chat/history` | Clear `history.jsonl` and reset `EXHAUSTED` agents | Returns `{"ok": true}` |
| `POST /chat/send` | Run single- or multi-agent turn via `dispatch_turn()` or forward to a worker | Body: `message` (`1..8000`), `project?`, `agents?`, `mode` (`coordinate`\|`parallel`), `timeout` (`5..600`, default `120`), `node_id?`; errors: `400`, `403`, `502`, `503` |
| `GET /chat/events` | Server-Sent Events stream for live channel updates | `text/event-stream` |
| `GET /chat/runs/{run_id}/stream` | Server-Sent Events stream for a specific run | `text/event-stream`; `404` for unknown `run_id` |
| `POST /chat/notify` | Send macOS banner (`osascript`), optional iMessage, and optional `ntfy` push | Body: `message`, `title`, `imessage_to?` (fallback `HERMES_IMESSAGE_TO`) |
| `GET /projects/{project_name}/checklist` | Get project git summary, checklist items, and progress | Errors: `403`, `404` |
| `POST /projects/{project_name}/checklist` | Add one (`title`) or batch (`items`) checklist entries | `agent` in `auto\|claude\|codex\|gemini\|grok\|muse\|local\|all`; errors: `400`, `403`, `404` |
| `PATCH /projects/{project_name}/checklist/{item_id}` | Update item `status`, `title`, or `agent` | Errors: `400`, `403`, `404` |
| `DELETE /projects/{project_name}/checklist/{item_id}` | Remove checklist item | Errors: `403`, `404` |
| `POST /projects/{project_name}/checklist/run-next` | Execute first `pending` item via `dispatch_turn()` | Optional `timeout` (`5..600`); errors: `403`, `404`, `503` |
| `POST /projects/{project_name}/checklist/{item_id}/run` | Execute a specific checklist item by ID | Optional `timeout` (`5..600`); errors: `403`, `404`, `503` |
| `GET /nodes` | Return registered nodes from `config/nodes.json` | `{"nodes": [...]}` |
| `GET /nodes/{node_id}/health` | Return local hub status or probe worker `/health` (4s timeout) | Sends `Bearer <NODE_AUTH_TOKEN>`; `404` for unknown `node_id` |
| `GET /preview/{project_name}/{asset_path}` | Serve sandboxed agent-built preview with strict CSP | Errors: `403`, `404` |

### Worker Node Daemon (`node_agent.py`, `:8766`)

| Method & Path | Purpose | Auth & Contract |
| :--- | :--- | :--- |
| `GET /health` | Worker readiness (`role: "worker-node"`, `agents`, `projects`) | Requires `Authorization: Bearer <NODE_AUTH_TOKEN>` (`401`/`503`) |
| `POST /chat/send` | Execute `dispatch_turn()` locally on worker node | Requires Bearer auth; body: `message`, `project?`, `timeout` (`5..600`) |

## Interfaces & Integrations

- **tri-chat (terminal client):** `overseer/bin/tri-chat` is a terminal REPL on the same channel as the PWA. It shares `history.jsonl`, the `@claude` / `@codex` / `@gemini` / `@grok` / `@muse` / `@all` / `@auto` mention syntax, keyword auto-routing, and the `coordinate` and `parallel` modes described above, so a conversation can move between desk and phone without losing context.
- **Voice CLI:** Planned `POST /chat/voice` integration accepting mobile/desktop audio → local `mlx-whisper` transcription → `dispatch_turn()` (see [voice-cli.md](voice-cli.md)).
- **Compute Nodes (Mac Studio / MacBook / Mobile):**
  - *Mac Studio (Primary Hub):* Runs `app_main.py` on `127.0.0.1:8765`, exposed via Tailscale Serve at `https://<hub-host>.<tailnet>.ts.net:8443`.
  - *MacBook (Worker & Operator):* Runs `node_agent.py` on `http://<worker-host>.<tailnet>.ts.net:8766` for remote probing/dispatch and acts as a dev workstation.
  - *Mobile (iPhone PWA):* Connects over Tailscale HTTPS `:8443` for group chat, readiness checks, and project checklist runs; notifications currently use macOS banners/iMessage with self-hosted `ntfy` planned.
- **Verification Suite:** `overseer/hermes_v2/scripts/run_tests.sh` runs `pytest` over `tests/test_hermes_v2.py` and `tests/test_project_checklist_e2e.py`, with an optional `--live` flag for local `127.0.0.1:8765` smoke checks.

## Open Questions

- **Concurrent checklist runs:** Worktrees isolate a single change today; define how several checklist items run in parallel (worktree plus `tmux` session per run) without colliding.
- **Transcript search:** Index the channel and checklists with SQLite FTS5 (optionally a semantic index) for cross-project recall.

Resolved and moved out of this list: per-request control-plane auth (now HttpOnly session, Bearer and Tailscale), progressive multi-agent replies (now Server-Sent Events), hub-to-worker turn forwarding (`node_id` on `/chat/send`), and mobile push delivery (`NTFY_TOPIC_URL` in `send_notification()`).
