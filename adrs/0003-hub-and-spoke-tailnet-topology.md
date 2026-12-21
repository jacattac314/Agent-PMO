# 0003: Hub-and-Spoke Topology on a Private Tailnet

- **Status:** Accepted
- **Date:** 2026-12-21
- **Tracks:** `hermes`

## Context

Work runs across an always-on Mac Studio, a MacBook and an iPhone. The operator needs one place that knows the state of every job and approval, reachable from the phone, without exposing anything to the public internet.

## Decision

- The **Mac Studio is the hub**: it runs the control plane on `127.0.0.1:8765` and holds the single SQLite source of truth.
- The hub is reachable only inside the operator's **Tailscale tailnet**, through Tailscale Serve on `:8443` (HTTPS). Nothing listens on a public interface.
- Other machines are **workers** running `node_agent.py` on `:8766`, which requires a Bearer token compared in constant time.
- The iPhone is an **operator surface** only (the PWA); it never executes work.

## Alternatives Considered

- **Peer-to-peer coordination:** no single point of failure, but it needs distributed consensus over jobs and approvals, which is far more than a one-operator system needs.
- **Hosted cloud control plane:** reachable anywhere, but it moves code, transcripts and credentials off private hardware and adds a hosting bill.

## Consequences

- **Positive:** One easy-to-reason-about state store; private by default; HTTPS on the phone without managing certificates.
- **Negative / Trade-offs:** The hub is a single point of failure, covered by restart recovery and backups ([runbook 0001](../runbooks/0001-hub-operations.md)); the tailnet is a perimeter, so the app still authenticates every operator session.
