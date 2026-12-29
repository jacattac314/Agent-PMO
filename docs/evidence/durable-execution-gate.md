# Durable execution state and specialization

This change extends the existing controller, not a new scheduler. It is stacked
on the operational ontology branch. SQLite is authoritative for execution
attempt ownership; agent prose is never a transition.

- Dispatch requires an approved running task and its current attempt number.
- A task cannot be marked verified by a metadata update.
- A verified terminal run and its task's exact commit are committed together.
- Verification requires the existing evidence gate, passing nonzero tests,
  a commit identifier and distinct reviewer identity bound to that commit.
- Heartbeat compare-and-set and attempt fencing reject stale completions.
  Restart does not reclaim an execution with a fresh heartbeat.
- Recovery records a corrective action and retry atomically, at most twice.
- Existing database files receive additive columns; no historical claim is
  retroactively upgraded.

## Specialization

Use the existing execution submit command with `--agent auto --specialty backend`
(or another category). The default `general` preserves previous routing.

Per project and category, terminal recorded attempts contribute to the
worker's success rate and elapsed time. The controller tries under-sampled
eligible editing workers first (three attempts each), then prefers smoothed verified
success with elapsed time as a tie-breaker. Every fifth completed attempt
allows continuing exploration. Old verified records without commit-bound
review evidence are excluded. Explicit agent choice and worker capability
restrictions remain unchanged. Routing is not authorization. Conversation IDs
are reused only when the retry remains on the same provider. The local
chat-only adapter is excluded from specialization until it can demonstrate
worktree editing; no available editor means wait without consuming retries.

This is a first adaptive dispatch step, not autonomous model training or
automatic editing of instructions. The existing paired benchmark catalog can
later support candidate instruction versions, holdout tests and separately
approved promotion/rollback. No cost measurement is available in this ledger.

## Validation boundary

The storage tests use disposable SQLite databases and synthetic evidence.
They exercise the transaction gate, not a live coding-agent or remote device.
The existing reviewer adapter can be deterministic; its name does not establish
an independently operated external reviewer. The trusted controller remains
the only producer of evidence; the database does not independently rerun tests
or authenticate arbitrary callers with direct filesystem access.

Strict sandbox acceptance runs on CI. On the local development host, neither
required sandbox backend was available, so the original strict suite and the
modified suite produced the same 21 failing assertions and one skip. The new
deterministic transaction, specialization, architecture, ontology and policy
tests passed. Do not treat this as a live or deployment approval.
