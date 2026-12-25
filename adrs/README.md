# Architecture Decision Records

Why the system is shaped the way it is. Each record captures the context, the decision, the alternatives and the consequences.

| ADR | Decision | Status | Date |
| :--- | :--- | :--- | :--- |
| [0001](0001-agent-pmo-structure.md) | Repository structure for specs, decisions and runbooks | Accepted | 2026-12-20 |
| [0002](0002-subscription-first-agent-routing.md) | Run agents on subscriptions through official CLIs, never metered APIs | Accepted | 2026-12-21 |
| [0003](0003-hub-and-spoke-tailnet-topology.md) | One hub, worker nodes and a phone surface on a private tailnet | Accepted | 2026-12-21 |
| [0004](0004-policy-gate-outside-the-model.md) | Authorization is decided in code, never by a model | Accepted | 2026-12-21 |
| [0009](0009-remote-control-as-mvp-control-path.md) | Claude Code Remote Control and SSH as the MVP control path | Proposed | 2026-12-25 |

To add one, copy [0000-template.md](0000-template.md) to `NNNN-short-kebab-title.md`, fill it in, and add a row above.
