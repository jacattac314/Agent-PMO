# Agent session provenance

This is an independent implementation inspired by [Palantir Agent Manager](https://www.palantir.com/docs/foundry/agent-manager/overview) and [Agent SDK](https://www.palantir.com/docs/foundry/agent-sdk/overview), not a Foundry integration.

The execution controller now persists declared dispatch settings and input
digests before calling a worker. Each attempt retains its own immutable
snapshot in the controller's SQLite record, including interrupted attempts.

| Record | Purpose |
| --- | --- |
| Configuration fingerprint | Compare identical declared agent, strategy, effort, timeout, reviewer and executor settings |
| Input digests and base commit | Trace the exact requested prompt/checks and starting Git revision without storing their text in the provenance record |
| Outcome | Existing terminal state, tested commit, test count, reviewer/commit and evidence gate |
| Unknown model version | Provider-resolved model version is not independently attested; never infer it from a provider name |

Inspect a historical run by its actual persisted ID:

```sh
python3 -m hermes.execution --db /path/to/controller.sqlite3 inspect-run run_EXAMPLE
```

The local health dashboard shows the configuration fingerprint alongside the
agent. Old database rows migrate without inventing metadata. The fingerprint
is not a signed receipt, a model identity, a permission boundary or a
certification of live reliability; the trusted controller/database is required.
Digest values are still local operational data and should not be published.

## Next stages

- Use fresh matched evaluations to compare declared configurations; retain
  failures, blocked and interrupted outcomes. Do not rank agents by sample
  sizes too small to support conclusions.
- Publish an owner-approved configuration registry with explicit activation,
  rollback and version-specific evaluation gates before automatic routing.
- Add scope-aware output authorization and drift monitoring without weakening
  the current approval/verification controls.
- A real Foundry connection requires authorized tenant access and supported
  credentials; no external service or dependency is installed by this work.
