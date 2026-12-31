# Architecture Decision Records

Why the system is shaped the way it is. Each record captures the context, the decision, the alternatives and the consequences.

| ADR | Decision | Status | Date |
| :--- | :--- | :--- | :--- |
| [0001](0001-agent-pmo-structure.md) | Repository structure for specs, decisions and runbooks | Accepted | 2026-12-20 |
| [0002](0002-subscription-first-agent-routing.md) | Run agents on subscriptions through official CLIs, never metered APIs | Accepted | 2026-12-21 |
| [0003](0003-hub-and-spoke-tailnet-topology.md) | One hub, worker nodes and a phone surface on a private tailnet | Accepted | 2026-12-21 |
| [0004](0004-policy-gate-outside-the-model.md) | Authorization is decided in code, never by a model | Accepted | 2026-12-21 |
| [0005](0005-cross-platform-worker-and-surface-node.md) | Cross-platform MacBook and Surface worker nodes with shared policy | Accepted | 2026-12-21 |
| [0006](0006-unified-aeil-and-eac-quality-gate.md) | Unified AEIL quality gate, EAC governance, and GitHub assurance | Accepted | 2026-12-21 |
| [0007](0007-vendor-neutral-provider-and-antigravity-adapter.md) | Vendor-neutral provider interface and fail-closed Antigravity adapter | Accepted | 2026-12-21 |
| [0008](0008-sandboxed-execution-and-oss-integrations.md) | Sandboxed worktree execution and pluggable open-source integrations | Accepted | 2026-12-24 |
| [0009](0009-remote-control-as-mvp-control-path.md) | Claude Code Remote Control and SSH as the MVP control path | Proposed | 2026-12-25 |
| [0010](0010-one-way-layers-and-standalone-cli.md) | One-way layers inside `hermes/` and a CLI that works without the hub | Accepted | 2026-12-31 |

To add one, copy [0000-template.md](0000-template.md) to `NNNN-short-kebab-title.md`, fill it in, and add a row above.
