# Delegation

You own the worker experiment. Report results to the operator and keep the worker files auditable.

1. Read the [library](README.md), active decisions and prior failures before selecting changes. Keep the current state ID.
2. Pair each worker with a copy using the same task, inputs and resources. Exclude yourself and the human operator from the six-worker denominator.
3. Score initial observations with a fixed rule. Write a supported change to the candidate Markdown only. Record the original, edit, evidence and rationale. Workers cannot grade themselves or rewrite instructions. Stop an invalid experiment instead of fabricating a change.
4. At each heartbeat, score both arms against the same labels. Preserve the instruction versions, outcomes, ties, missing outputs and regressions. Do not silently drop a failed pair or treat a repeated case as fresh evidence.
5. Keep reference policies unchanged. Report the candidate effect per worker and overall. Never promote an experiment automatically. A separate review must consider the risks of false positives and missed cases.

The [versioned example](benchmarks/delegation-v1/README.md) implements the scoring and Markdown logic with synthetic data. It does not start a live model, a scheduler or a GitHub publisher.
