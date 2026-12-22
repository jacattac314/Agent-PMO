# Runbook 0001: Start, Verify and Recover the Hermes Hub

- **Owner / Track:** `hermes`
- **Target Host:** Mac Studio (hub)
- **Last Verified:** 2026-12-22 (`GET /hermes/readiness` 12/12, `POST /ops/backup` ok, Tailscale `:8443` active)

## Purpose

Bring the Hermes control plane up after a reboot or crash, confirm it is healthy, and recover from the common failures.

## Prerequisites

- The private implementation checked out at `overseer/hermes_v2/`, with its local `.env` in place (never committed).
- Tailscale running and signed in to the operator's tailnet.
- The agent CLIs installed and signed in to their subscriptions (`claude`, `codex`, `gemini`); see [ADR 0002](../adrs/0002-subscription-first-agent-routing.md).

## Procedure

1. **Start the control plane.** From `overseer/hermes_v2/`, run `./start.sh`. It launches `uvicorn app_main:app --host 127.0.0.1 --port 8765`, bound to localhost only.
2. **Expose it to the tailnet.** Confirm Tailscale Serve is forwarding HTTPS `:8443` to `127.0.0.1:8765` (`tailscale serve status`).
3. **Open the PWA** at `https://<hub-host>.<tailnet>.ts.net:8443` from a tailnet device and unlock the session with the access token.

## Verification

1. `GET /hermes/readiness` returns the 12-point audit; investigate any failing check before running work.
2. `GET /chat/health` lists the expected agents, allowed project roots and nodes.
3. `./scripts/run_tests.sh` passes; add `--live` to smoke-test the running hub on `127.0.0.1:8765`.
4. For each worker, `GET /nodes/{node_id}/health` returns healthy (a `401` or `503` means the worker's token is missing or wrong).

## Rollback / Recovery

| Symptom | Action |
| --- | --- |
| PWA unreachable from the phone | Check `tailscale status` on both devices, then `tailscale serve status` on the hub. Confirm the hub still answers on `127.0.0.1:8765`. |
| Hub crashed mid-run | Restart with `./start.sh`. SQLite (WAL) recovers state; jobs with an unknown outcome stay unresolved for review and are **not** replayed automatically. |
| An agent is marked exhausted | It hit its plan limit; failover continues with other agents. Exhaustion resets on restart or `DELETE /chat/history`. |
| A worker returns `401` / `503` | Re-sync `NODE_AUTH_TOKEN` between the hub and the worker (`.env` or `~/.hermes_node_token`). |
| State looks wrong after a crash | Stop the hub and restore the latest online SQLite backup before restarting. |
