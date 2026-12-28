# Delegation v1

[Results](sample/README.md) · [Machine-readable evidence](sample/index.json) · [Library](../../README.md)

This is a reproducible synthetic test of the control loop. Scout filters related work, Forge screens feasibility and Atlas flags overlap. The six workers are deterministic policy instances. Success means agreement with a supplied binary label. These scores do not evaluate patent quality or real model capability.

## Method

Each input contains four binary cues in the order specified in that worker's Markdown. A worker answers yes if at least the configured minimum are present. Delegation alone receives the expected label for scoring. On eight calibration examples per role, it picks the most accurate minimum from one through four, preferring the smallest change on ties. It stops if no improvement is supported. It writes one candidate per original and freezes both for the comparison.

Each heartbeat compares eight identical cases per pair, or 24 decisions per arm. The three batches contain 72 paired case IDs. Some cue patterns repeat and can have different judgments because the four cues omit context. The labels are illustrative. Do not infer statistical independence or promote a policy from these examples. The dashboard labels later passes as replays.

## Reproduce from the repository root

Use Node 18 or later. No package installation, credentials or network access are needed.

```sh
node knowledge/benchmarks/delegation-v1/run.mjs verify
node --test knowledge/benchmarks/delegation-v1/test.mjs
python3 scripts/library.py delegation
```

To capture a new replay, run `node knowledge/benchmarks/delegation-v1/run.mjs capture knowledge/benchmarks/delegation-v1/replay-002` with a fresh directory name. Verify it with `node knowledge/benchmarks/delegation-v1/run.mjs verify knowledge/benchmarks/delegation-v1/replay-002`. The runner refuses overwrites. Review new records before committing. Use a different suite version for changed labels, policies or scoring. The offline dashboard replays this suite locally without writing to GitHub.
