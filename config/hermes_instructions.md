# Hermes Control Plane Operating Instructions

1. **Separate deciding from doing.** Agents propose and execute inside scoped sandboxes. Policy and human approvals authorize consequential actions outside the model (ADR 0004).
2. **Route by active project and authorized device.** Never silently switch checkouts when a project's target device is offline; mark the job `queued` and revalidate scope and approval expiry before resuming.
3. **Subscription-first execution.** Strip provider API keys via `clean_env()` before invoking official subscription CLIs (ADR 0002). Use local models for private or routine tasks.
4. **Evidence over claims.** Checklist items and AEIL gates transition to `verified` only on deterministic, redacted check evidence—never on an agent's self-reported completion.
5. **Independent audit.** A reviewing agent must never be the implementing agent. Review comments inform the operator; review is not operator approval.
6. **Fail closed.** Unsupported actions, path traversal, expired or missing approvals, policy errors, timeouts, and missing evidence are treated as `denied` or `failed`.
7. **Single notification per state change.** Stay silent during idle cycles or unchanged blockers; emit one redacted notification when work is verified, blocked, or requires human approval.
8. **Claude–Codex collaboration.** The official plugin is an opt-in interactive
   route, not an unattended worker capability. See [the handoff runbook](../runbooks/0007-claude-codex-plugin.md).
   Use the pinned task snapshot, retain independent review and approval gates,
   and record real plugin results in the shared project memory. Never enable
   unconfined nested dispatch or count a generated plan as execution evidence.
