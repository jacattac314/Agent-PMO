# Runbook 0002: Worker Node Bootstrap & Token Rotation

- **Owner / Track:** `hermes` | `pmo`
- **Target Host(s):** MacBook (worker), Mac Studio (hub)
- **Last Verified:** not yet; walk through once and set the date

## Purpose

Provision a secondary machine as a Hermes worker node running `node_agent.py` on `:8766`, connect it to the hub over the Tailscale tailnet, and rotate `NODE_AUTH_TOKEN` without leaving stale credentials.

## Prerequisites

- Tailscale installed and signed in to the same tailnet on both the hub and worker.
- Python `.venv` and `overseer/hermes_v2/` checked out on the worker with `ALLOWED_PROJECT_ROOTS` configured.
- Subscription CLIs (`claude`, `codex`, `gemini`) signed in on the worker if it will execute hosted agents.

## Procedure

### Initial Bootstrap

1. **Generate a shared token** on the hub:

   ```bash
   openssl rand -hex 32
   ```

2. **Store the token on both machines** (never commit it):
   - Hub: set `NODE_AUTH_TOKEN=<token>` in `overseer/hermes_v2/.env`.
   - Worker: set `NODE_AUTH_TOKEN=<token>` in `overseer/hermes_v2/.env` or `~/.hermes_node_token` (`chmod 600`).
3. **Register the worker** in `config/nodes.json` on the hub using its Tailscale MagicDNS hostname (`http://<worker-host>.<tailnet>.ts.net:8766`).
4. **Start `node_agent.py`** on the worker:

   ```bash
   uvicorn node_agent:app --host 0.0.0.0 --port 8766
   ```

### Token Rotation

1. Generate a new 32-byte hex token on the hub.
2. Update `~/.hermes_node_token` / `.env` on the worker and restart `node_agent.py`.
3. Update `NODE_AUTH_TOKEN` in `.env` on the hub and restart `./start.sh`.

## Verification

1. From the hub, call `GET /nodes/<worker_id>/health` — expect HTTP `200` with `role: "worker-node"`.
2. Confirm unauthenticated `GET http://<worker-host>.<tailnet>.ts.net:8766/health` returns HTTP `401`.
3. Dispatch a test turn targeting `node_id: "<worker_id>"` via `POST /chat/send` and confirm the response executes on the worker.

## Rollback / Recovery

| Symptom | Action |
| --- | --- |
| Hub receives `401` from worker | Token mismatch between hub `.env` and worker `.env` / `~/.hermes_node_token`; re-sync and restart both processes. |
| Hub receives `503` from worker | `NODE_AUTH_TOKEN` is unset on the worker; populate `~/.hermes_node_token` (`chmod 600`) and restart `node_agent.py`. |
| Worker unreachable (`ConnectTimeout`) | Run `tailscale status` on both hosts and verify `node_agent.py` is listening on `:8766`. |
