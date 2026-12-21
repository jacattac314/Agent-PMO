# Architecture

[Back to the overview](../README.md)

Agent PMO is the project. **Hermes** is its coordinator. This page explains the boundaries, the trade-offs behind them and the gates that prove them. Interface-level detail is in the [Hermes v2 spec](hermes-agent-v2.md).

## Boundaries and responsibilities

| Layer | Responsibility |
| --- | --- |
| **Operator UI** | Mobile or desktop chat, active-project context, progress checklist, approval decisions, and one summary with expandable evidence. |
| **Coordinator (Hermes)** | Resolve the project and a permitted device, select an agent, track state, and apply deadlines and a bounded delegation budget. |
| **Policy boundary** | A deterministic decision outside the model: allow a scoped action, pause for human approval, or deny it. A model reply is never authorization ([ADR 0004](../adrs/0004-policy-gate-outside-the-model.md)). |
| **Device adapter** | Execute only a supported, scoped action on an authorized device, and return status plus bounded, redacted evidence. |
| **Local state** | Persist jobs, approvals and trace references. SQLite on a single hub is the baseline, not a distributed-coordination claim ([ADR 0003](../adrs/0003-hub-and-spoke-tailnet-topology.md)). |

## Trade-offs

- **Single hub vs. distributed control.** One hub makes state and coordination easy to reason about, but it is a single point of failure. The answer is explicit restart and recovery behavior, not a cluster.
- **Human approval vs. speed.** Only defined low-risk actions auto-run. An approval is bound to an exact action, project, device and expiry, and is revalidated at dispatch; an old approval never authorizes a different action. Unsupported operations and policy errors count as denied.
- **Offline queue vs. duplicate execution.** Every job has an ID and dispatch is idempotent. Reads retry when safe; a side effect is never blindly replayed after an ambiguous failure.
- **Local-first vs. fully offline.** Coordination state stays local. Provider-backed agents still need connectivity; local inference is an optional route, not a claim that all work is offline.
- **Evidence vs. privacy.** Record the outcome, timing and a bounded reference to the relevant output. Raw transcripts, credentials, private paths and unredacted logs are never published. An event log alone is not tamper-proof.

## Verification gates

These are the properties a release must demonstrate. The [example run](walkthrough.md) walks through them as a scenario.

1. A denied or expired approval produces no dispatch event.
2. An offline device stays queued and revalidates before dispatch.
3. A duplicate dispatch ID never causes a second side effect.
4. Timeouts, denials and missing evidence never become a success summary.
5. The mobile UI reconnects and reconciles against persisted state without losing the operator's decision.

What's next for tooling is in the [open-source shortlist](tooling.md).
