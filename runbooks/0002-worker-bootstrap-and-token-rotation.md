# Runbook 0002: Worker Node Bootstrap & Token Rotation (MacBook & Surface)

- **Owner / Track:** `hermes` | `pmo`
- **Target Hosts:** MacBook (`macos` worker) and Surface (`windows` worker)
- **Last Verified:** automated cross-platform HTTP tests verified in CI; live hardware activation pending

## Purpose

Bootstrap a remote worker running `hermes/worker.py` on `:8766` inside the private Tailscale tailnet, register it with the Mac Studio hub, and rotate `NODE_AUTH_TOKEN` safely without committing secrets.

## Prerequisites

- Tailscale installed and joined to the operator's tailnet on both the hub and worker.
- Python 3.10+ with `fastapi` and `uvicorn` installed (`pip install -e ".[server]"`).
- Official agent CLIs signed in on consumer subscriptions (ADR 0002); no metered API keys exported in shell profiles.
- Project checkouts located under `ALLOWED_PROJECT_ROOTS` (e.g., `~/Projects` on macOS or `C:\Users\<operator>\Projects` on Surface).

## Bootstrap Procedure

1. **Generate a shared worker token** (never commit to Git):

   ```bash
   python3 -c "import secrets; print(secrets.token_urlsafe(32))"
   ```

2. **Store the token locally with restricted permissions:**
   - **MacBook (macOS):** write to `~/.hermes_node_token` (`chmod 600 ~/.hermes_node_token`) or local `.env` (`NODE_AUTH_TOKEN=...`).
   - **Surface (Windows PowerShell):** store in local `.env` or `$HOME\.hermes_node_token` with user-only ACL (`icacls $HOME\.hermes_node_token /inheritance:r /grant:r "$env:USERNAME:F"`).
3. **Start the worker bound to the Tailscale interface (never `0.0.0.0` on public Wi-Fi):**

   ```bash
   hermes-worker --node-id macbook --host <tailscale-ip> --port 8766 --root ~/Projects
   ```

   On Surface (Windows):

   ```powershell
   hermes-worker --node-id surface --host <tailscale-ip> --port 8766 --root C:\Users\<operator>\Projects
   ```

4. **Register the node in hub `config/nodes.json`** (copied from `config/nodes.example.json`, kept untracked in local deployment) using `<worker-host>.<tailnet>.ts.net:8766`.

## Verification

1. From the Mac Studio hub, verify authenticated health probing:
   `GET /nodes/macbook/health` and `GET /nodes/surface/health` return `online: true` and the expected `platform` (`macos` / `windows`).
2. Confirm unauthenticated probe returns HTTP `401` (or `503` if token is missing).
3. Dispatch a read-only turn to the worker via `POST /chat/send` with `"node_id": "macbook"` (or `"surface"`) and confirm the response carries `"forwarded_to"` and appears in `GET /chat/search`.

## Token Rotation Procedure

1. Generate a fresh 32-byte URL-safe token.
2. Stop the target worker daemon, update `~/.hermes_node_token` (or `.env`) on the worker, and restart `hermes-worker`.
3. Update `NODE_AUTH_TOKEN` in the hub's local `.env` and restart the hub (`./start.sh`).
4. Confirm `GET /nodes/{node_id}/health` returns `200` and `GET /hermes/readiness` passes `worker_node_auth`.
5. If any queued jobs accumulated during rotation, run `POST /nodes/{node_id}/flush` so Hermes revalidates scope and approval expiry before dispatch.
