# 0007: Vendor-Neutral Provider Interface and Optional Antigravity Adapter

- **Status:** Accepted
- **Date:** 2026-12-21
- **Tracks:** `hermes` | `tri-chat`

## Context

Hermes coordinates Claude, Codex/GPT, Gemini, Grok, Muse, and local models, and plans to support an optional Antigravity headless execution route (Hermes v1.2). Tightly coupling Hermes to any single CLI or provider would compromise failover resilience and risk bypassing Hermes's external policy boundary.

## Decision

- Define a vendor-neutral `AgentProvider` interface (`hermes/providers.py`) exposing `capabilities()`, `health()`, `plan()`, `execute()`, and `cancel()`, returning structured, redacted `ProviderResult` evidence.
- Implement `AntigravityAdapter` (`hermes/antigravity_adapter.py`) as an optional, injectable subprocess adapter with:
  - an explicit binary and flag allowlist (`shell=False`, shell metacharacters rejected),
  - fail-closed permission evaluation via `PolicyEngine` before any subprocess launches,
  - strict JSON output parsing, bounded output truncation, secret redaction, timeouts, and cooperative cancellation,
  - persistent quota exhaustion detection (`quota_state`) with automatic failover back to direct subscription CLIs and local models.
- Keep `live_enabled=False` and `live_verified=False` by default until official CLI/SDK contracts, authentication, quotas, and sandbox enforcement are verified live on an approved worker.

## Alternatives Considered

- **Direct shell invocation of provider CLIs:** Concise, but exposes command-injection vectors and prevents mocked contract testing.
- **Replace direct agents with one orchestrator provider:** Removes provider diversity and creates a single quota bottleneck.

## Consequences

- **Positive:** All 8 P0 contract gates (dispatch, timeout, malformed output, denied permission, cancellation, redaction, failover, no shell injection) run deterministically in CI without live credentials or metered billing.
- **Negative / Trade-offs:** Live Antigravity activation requires an explicit opt-in flag after hardware verification.
