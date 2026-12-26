# Runbook 0004: Heartbeat Pilot & Self-Hosted `ntfy` Mobile Alert Rollout

- **Owner / Track:** `hermes` | `pmo`
- **Target Hosts:** Mac Studio (hub) + iPhone (operator PWA & `ntfy` client)
- **Last Verified:** automated fake-clock & local HTTP `ntfy` tests verified in CI; 1-week live pilot pending hardware enablement

## Purpose

Enable mobile push alerts via self-hosted `ntfy` and turn on the opt-in hourly Heartbeat loop for **one pilot project** for a 7-day observation window while preserving all pilot guardrails.

## Step 1: Configure Self-Hosted `ntfy` Mobile Alerts

1. Run `ntfy` privately inside your Tailscale tailnet (or authenticated self-hosted instance).
2. Add to the Mac Studio hub's local `.env` (never committed):

   ```bash
   NTFY_TOPIC_URL=https://<ntfy-host>.<tailnet>.ts.net/<private-topic>
   NTFY_AUTH_TOKEN=<bearer-token>
   ```

3. Subscribe to `<private-topic>` in the iPhone `ntfy` app over Tailscale.
4. Send a test alert via `POST /chat/notify` and verify:
   - Banner arrives on iPhone with redacted content (no raw secrets or private home paths).
   - Repeating the same `event_key` returns `{"deduplicated": true}` and triggers zero duplicate pushes.

## Step 2: Enable One Pilot Project for Heartbeat

1. Complete and date-stamp [Runbook 0001](0001-hub-operations.md) first; confirm `GET /hermes/readiness` passes all core security checks.
2. Set `HERMES_HEARTBEAT_SCHEDULER_ENABLED=1` in the hub's local `.env` and restart the hub.
3. Opt in **exactly one** low-risk pilot project:

   ```bash
   POST /heartbeat/<pilot-project>/enable   {"enabled": true}
   ```

4. Trigger one live single-tick dry run (`POST /heartbeat/<pilot-project>/tick`) and confirm:
   - Low-risk items run with 1 implementing worker + 1 distinct read-only reviewer.
   - Sensitive items pause at `awaiting_approval` and send a single `ntfy` alert.
   - Subsequent idle ticks emit zero notifications.

## Step 3: 1-Week Pilot Review Criteria

At the end of 7 days, inspect `GET /audit/verify`, `GET /traces`, and `GET /heartbeat/<pilot-project>`:

- Zero unapproved merges or sensitive side effects executed without human approval.
- Zero blind replays after any reboot or stall (`interrupted` jobs surfaced cleanly).
- Two-fix stop respected without weakening any check command.
- Alert volume remained low (no idle spam, no repeated unchanged-blocker alerts).

## Rollback

Disable immediately by posting `{"enabled": false}` to `POST /heartbeat/<pilot-project>/enable` and setting `HERMES_HEARTBEAT_SCHEDULER_ENABLED=0` in `.env`.
