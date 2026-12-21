# 0004: Deterministic Policy Gate Outside the Model

- **Status:** Accepted
- **Date:** 2026-12-21
- **Tracks:** `hermes`

## Context

Agents can propose consequential actions: merging code, running commands, sending notifications. A model's output can be wrong, or steered by text it read (prompt injection). If an agent's reply could authorize its own action, one bad output could take an irreversible step.

## Decision

- Every action passes a **deterministic policy check in code** before dispatch: allow, hold for operator approval, or deny.
- An approval is bound to an exact **action, project, device and expiry**, and is revalidated at dispatch time.
- Unsupported operations, policy errors, timeouts and missing evidence are treated as **denied or failed**, never as success.
- Agent changes land in an isolated git worktree; only the operator's **Approve & Merge** integrates them.
- A reviewer agent may comment, but **review is not approval**.

## Alternatives Considered

- **Let the agent decide what's safe:** fastest, but it makes the model the security boundary.
- **Approve everything manually:** safest, but it turns the operator into a bottleneck and defeats unattended work.

## Consequences

- **Positive:** A bad or injected model output cannot authorize itself; approvals are auditable and specific.
- **Negative / Trade-offs:** The list of low-risk auto-run actions has to be maintained deliberately; some work waits for the operator.
