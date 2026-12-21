# Architecture decisions

[Back to the showcase](../README.md)

Agent PMO is the project. Hermes is the proposed coordinator. This case study describes the target design, not a review or certification of the private prototypes.

## Boundaries and responsibilities

| Layer | Proposed responsibility |
| --- | --- |
| Operator UI | Mobile or desktop chat, active-project context, progress checklist, approval decision, and one summary with expandable evidence. |
| Coordinator | Resolve the project and a permitted device; select an agent; track state; apply deadlines and a bounded delegation budget. |
| Policy boundary | Make a deterministic decision outside the model: allow a scoped action, pause for human approval, or deny it. A model response is never authorization. |
| Device adapter | Execute only a supported, scoped action on an authorized device. Return status and bounded, redacted evidence. |
| Local state | Persist job state, approvals, and trace references. SQLite is the single-hub baseline, not a distributed coordination claim. |

## Trade-offs I would validate first

- **Single hub vs. distributed control:** one hub makes state and coordination easier to reason about, but it is a single point of failure. Start with explicit restart and recovery behavior, not a cluster.
- **Human approval vs. speed:** auto-run only defined low-risk actions. Bind approval to an exact action, project, device, and expiry. Revalidate when dispatching; an old approval does not authorize a different action. Treat unsupported operations and policy errors as denied.
- **Offline queue vs. duplicate execution:** persist a job ID and require idempotency around dispatch. Retry reads only when safe; never blindly replay a side effect after an ambiguous failure.
- **Local-first vs. fully offline:** keep coordination state local. Provider-backed adapters may still require connectivity and provider access. Local inference is an optional route, not a claim that all work is offline.
- **Evidence vs. privacy:** record the outcome, timing, and a bounded reference to relevant output. Do not publish raw transcripts, credentials, private paths, or unredacted logs. An event log alone is not tamper-proof.

## Verification gates for a future implementation

1. A denied or expired approval produces no dispatch event.
2. An offline device remains queued and revalidates before dispatch.
3. A duplicate dispatch ID does not cause a second side effect.
4. Timeouts, denials and missing evidence never become a success summary.
5. The mobile UI reconnects and reconciles against persisted state without losing the operator's decision.

See the [illustrative walkthrough](walkthrough.md) and [open-source roadmap](tooling.md).
