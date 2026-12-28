# Hermes System Architecture — v1.3 (Corrective AEIL & Consolidation)

- **Status:** Core runtime and corrective AEIL framework verified in automated unit/integration tests; live OpenHands SDK, live Antigravity CLI, and physical hardware rollout (Mac Studio, MacBook, Surface, iPhone) remain explicitly **unverified until run on hardware**.
- **Baseline:** Owner 7-layer architecture (v1.0, 2026-12-21) → v1.1 optional Antigravity route → v1.2 EAC governance & unified AEIL → v1.3 reuse-before-build consolidation, opt-in `OpenHandsAdapter`, mandatory corrective AEIL state machine, and 30-task controlled pilot harness ([ADR 0010](../../adrs/0010-reuse-before-build-and-corrective-aeil.md), [Consolidation & Migration Register](CONSOLIDATION-AND-MIGRATION-REGISTER.md)).

```mermaid
flowchart TD
 U["1. User experience: iPhone, Mac, Surface (Voice, Chat, Approvals, ntfy)"] --> G["2. Secure gateway: Auth, Tailscale HTTPS, CSRF, node_id routing"]
 G --> H["3. Hermes Control Plane: Planning, Portfolio, Policy, Heartbeat, SQLite WAL+FTS5"]
 H --> E["EAC Governance: Blind proposals, anchored evidence, independent challenge, deterministic decision"]
 E --> A["4a. Optional adapters: Antigravity + OpenHands SDK (live_verified=false)"]
 E --> D["4b. Direct subscription CLIs & local models: Claude, Codex/GPT, Gemini, Grok, Muse, Local"]
 A --> W["5. Distributed Execution Plane: Mac Studio, MacBook, Surface (isolated git worktrees)"]
 D --> W
 W --> Q["6. Corrective AEIL Gate: DETECTED -> PROPOSED(3) -> RANKED -> SELECTED -> EXECUTING -> TESTING -> REVIEWING -> VERIFIED -> CHECKPOINTED"]
 Q -->|FAILED -> NEXT_ELIGIBLE_OPTION| W
 Q -->|0 eligible / exhausted -> BLOCKED -> ESCALATED| H
 Q --> S["7. Persistent System of Record: GitHub (read-only + assurance/), SQLite WAL, SHA-256 Evidence, Hash-Chained Audit & Traces"]
 S --> H
```

## Implementation Map

| Layer / Capability | Module | Verification Status |
| :--- | :--- | :--- |
| Operator PWA & Control Plane Hub | `hermes/hub.py`, `hermes/static/index.html`, `hermes/events.py`, `hermes/readiness.py` | **Verified in CI** (live HTTP + XSS/CSP/CSRF/cookie tests) |
| Shared Policy Gate & Security | `hermes/policy.py`, `hermes/security.py`, `hermes/redaction.py` | **Verified in CI** (fail-closed, sandbox roots, approval expiry/binding, `openhands` in `AGENT_ACTORS`) |
| EAC Governance | `hermes/eac.py` | **Verified in CI** (blind isolation, self-review blocked, deterministic verdict) |
| Vendor-Neutral Providers & Router | `hermes/providers.py`, `hermes/router.py` | **Verified in CI** (`clean_env()`, 3-stage coordinate/parallel, persistent failover) |
| Antigravity Subprocess Adapter | `hermes/antigravity_adapter.py` | **Mocked P0 gates verified in CI** (8/8 contract gates); **live CLI NOT RUN** |
| OpenHands SDK Adapter (opt-in) | `hermes/openhands_adapter.py` | **Synthetic contract & temp-git tests passing** (7/7 tests); **live SDK NOT RUN** (`live_verified=False`) |
| Cross-Platform Worker & Dispatcher | `hermes/worker.py`, `hermes/dispatcher.py` | **Verified in CI** (live Hub↔Surface HTTP, offline queue, reconnect revalidation, idempotency) |
| Worktrees, Parallel Checklists, Heartbeat | `hermes/worktree.py`, `hermes/checklist.py`, `hermes/heartbeat.py` | **Verified in CI** (real git worktrees, Approve & Merge, Discard, fake-clock pilot) |
| Unified AEIL & Corrective Framework | `hermes/aeil.py`, `hermes/corrective.py`, `assurance/` | **Verified locally** (`test_corrective_execution` 10/10, `test_aeil_and_assurance` 3/3, `test_assurance_*` 18/18) |
| 30-Task Controlled Pilot Harness | `hermes/experiment_harness.py` | **Verified locally** (`pilot_only=True`, deterministic synthetic mode; not live-LLM benchmark) |
| Voice, `ntfy` Alerts, Read-Only GitHub | `hermes/voice.py`, `hermes/notifications.py`, `hermes/github_readonly.py` | **Verified in CI** (audio disposal, WER benchmark, local `ntfy` HTTP, read-only PR checks) |
| Durable Storage, FTS5, Audit, Traces | `hermes/storage.py`, `hermes/telemetry.py` | **Verified in CI** (WAL recovery, online backup, FTS5, hash-chain tamper check, OTel bridge) |

## P0 Antigravity & OpenHands Integration Gates

- **Mocked / synthetic contract gates (PASSING in `tests/test_providers_antigravity_router.py` and `tests/test_openhands_adapter.py`):**
  1. Successful allowlisted dispatch (`shell=False`, `live_verified=False`, `yolo=False`)
  2. Timeout handling (`exit_code=124`)
  3. Malformed output fails closed (`exit_code=65`)
  4. Denied permission / missing operator approval / agent self-approval blocks BEFORE runner invocation
  5. Cooperative cancellation (`cancelled=True`, `exit_code=130`)
  6. Secret and private-path redaction plus `clean_env()` stripping of metered API keys
  7. Quota exhaustion failover to direct agents (`claude` → `gemini` → `codex` → `local`)
  8. Shell-injection, unknown-flag (`--allow yolo`), metered model, and non-loopback endpoint rejection
- **Live gates (NOT RUN — pending hardware):**
  - Verify official Antigravity CLI version, flags, auth, quotas, and sandbox enforcement on an approved worker before toggling `live_enabled=True`.
  - Install optional `hermes-pmo[openhands]` on Python `>=3.12` hardware and bind an audited tool wrapper before enabling live OpenHands `LocalConversation`.
