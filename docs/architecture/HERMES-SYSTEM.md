# Hermes System Architecture — v1.2 (Implemented Reference & Living Plan)

- **Status:** Reference implementation built and verified in automated CI (`31/31` tests in `tests/`); live Antigravity CLI contracts and physical hardware rollout (Mac Studio, MacBook, Surface, iPhone) remain explicitly **unverified until run on hardware**.
- **Baseline:** Owner 7-layer architecture (v1.0, 2026-12-21) → v1.1 optional Antigravity route → v1.2 EAC governance, vendor-neutral provider abstraction, cross-platform Surface/MacBook workers, and unified AEIL quality gate.

```mermaid
flowchart TD
 U["1. User experience: iPhone, Mac, Surface (Voice, Chat, Approvals, ntfy)"] --> G["2. Secure gateway: Auth, Tailscale HTTPS, CSRF, node_id routing"]
 G --> H["3. Hermes Control Plane: Planning, Portfolio, Policy, Heartbeat, SQLite WAL+FTS5"]
 H --> E["EAC Governance: Blind proposals, anchored evidence, independent challenge, deterministic decision"]
 E --> A["4a. Antigravity provider adapter (optional, live_verified=false)"]
 E --> D["4b. Direct subscription CLIs & local models: Claude, Codex/GPT, Gemini, Grok, Muse, Local"]
 A --> W["5. Distributed Execution Plane: Mac Studio, MacBook, Surface (isolated git worktrees)"]
 D --> W
 W --> Q["6. AEIL Quality Gate: Implement -> Test -> Independent Audit -> Correct -> Retest -> Verify -> Checkpoint"]
 Q -->|failure retry| W
 Q --> S["7. Persistent System of Record: GitHub (read-only + assurance/), SQLite, SHA-256 Evidence, Hash-Chained Audit & Traces"]
 S --> H
```

## Implementation Map

| Layer / Capability | Module | Verification Status |
| :--- | :--- | :--- |
| Operator PWA & Control Plane Hub | `hermes/hub.py`, `hermes/static/index.html`, `hermes/events.py`, `hermes/readiness.py` | **Verified in CI** (live HTTP + XSS/CSP/CSRF/cookie tests) |
| Shared Policy Gate & Security | `hermes/policy.py`, `hermes/security.py`, `hermes/redaction.py` | **Verified in CI** (fail-closed, sandbox roots, approval expiry/binding) |
| EAC Governance | `hermes/eac.py` | **Verified in CI** (blind isolation, self-review blocked, deterministic verdict) |
| Vendor-Neutral Providers & Router | `hermes/providers.py`, `hermes/router.py` | **Verified in CI** (`clean_env()`, 3-stage coordinate/parallel, persistent failover) |
| Antigravity Subprocess Adapter | `hermes/antigravity_adapter.py` | **Mocked P0 gates verified in CI** (8/8 contract gates); **live CLI NOT RUN** |
| Cross-Platform Worker & Dispatcher | `hermes/worker.py`, `hermes/dispatcher.py` | **Verified in CI** (live Hub↔Surface HTTP, offline queue, reconnect revalidation, idempotency) |
| Worktrees, Parallel Checklists, Heartbeat | `hermes/worktree.py`, `hermes/checklist.py`, `hermes/heartbeat.py` | **Verified in CI** (real git worktrees, Approve & Merge, Discard, fake-clock pilot) |
| Unified AEIL & GitHub Assurance | `hermes/aeil.py`, `assurance/` | **Verified in CI** (retry budget, SHA-256 manifest tamper check, hourly PR/CI gate) |
| Voice, `ntfy` Alerts, Read-Only GitHub | `hermes/voice.py`, `hermes/notifications.py`, `hermes/github_readonly.py` | **Verified in CI** (audio disposal, WER benchmark, local `ntfy` HTTP, read-only PR checks) |
| Durable Storage, FTS5, Audit, Traces | `hermes/storage.py`, `hermes/telemetry.py` | **Verified in CI** (WAL recovery, online backup, FTS5, hash-chain tamper check, OTel bridge) |

## P0 Antigravity Integration Gates

- **Mocked contract gates (PASSING in `tests/test_providers_antigravity_router.py`):**
  1. Successful allowlisted dispatch (`shell=False`, `live_verified=False`)
  2. Timeout handling (`exit_code=124`)
  3. Malformed output fails closed
  4. Denied permission / missing operator approval blocks BEFORE subprocess invocation
  5. Cooperative cancellation (`cancelled=True`)
  6. Secret and private-path redaction
  7. Quota exhaustion failover to direct agents (`claude` → `gemini` → `codex` → `local`)
  8. Shell-injection and unknown-flag rejection
- **Live gates (NOT RUN — pending hardware):**
  - Verify official Antigravity CLI version, flags, auth, quotas, and sandbox enforcement on an approved worker before toggling `live_enabled=True`.
