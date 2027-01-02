# Hermes benchmark scorecard

Baseline: January 1, 2027. This scorecard separates software checks, controlled
workflows and live agent performance. Never treat a passing fixture, a reported
claim, a skipped test or a blocked execution as a completed live task.

## Current evidence

| Metric | Latest verified result | Target |
| --- | --- | --- |
| Linux regression suite | 354 passed / 356 cases; 2 skipped | All applicable tests pass |
| macOS runner | 354 passed / 356 cases; 2 skipped | Passing native execution suite |
| Controlled certification rounds | Linux CI 3/3; macOS CI 3/3; local 0/3 (sandbox unavailable) | 3/3 independent fixture rounds |
| Unattended live intake-to-delivery | 0/3 certified | 3 consecutive real runs |
| Historical benchmark references | 30/30 old-fail / known-fix-pass | Development regression coverage |
| Fresh paired live tasks | 0/30 executed | 30 matched tasks minimum |
| Verified completion uplift | Not measured | Positive paired effect with uncertainty |
| Cost per verified task | Not measured | No worse at equal budget |
| Human interventions / task | Not measured | Fewer than single-agent baseline |
| Fault recovery rate | Controlled tests only | Measured across live fault trials |

Release evidence: [PR #41](https://github.com/jacattac314/Agent-PMO/pull/41) passed all four PR workflows and was merged. The [main-branch controller CI run](https://github.com/jacattac314/Agent-PMO/actions/runs/53223807214) on release commit `3cd5d60434436a243df82d587a62a55d0b46eb55` verified 354 of 356 full-suite checks (two skipped) and 3/3 controlled rounds (five tests each) on both [Ubuntu](https://github.com/jacattac314/Agent-PMO/actions/runs/53223807214/job/164820511971) and [macOS](https://github.com/jacattac314/Agent-PMO/actions/runs/53223807214/job/164820511558). Both report zero live agent runs. The [main CI workflow](https://github.com/jacattac314/Agent-PMO/actions/runs/53223807146) also passed. These are results for that exact release commit, not an assertion about future commits.

A separate earlier local reproduction ran 351 tests and recorded 21 failures, 8 setup
errors and 1 skip, largely attributable to the unavailable strict sandbox and
read-only home. These are not counted as passing tests. The new preflight
prevents dispatch when strict test execution is unavailable.

## External reference benchmarks

| Benchmark | Measures | Hermes result |
| --- | --- | --- |
| [Terminal-Bench 4.1](https://www.tbench.ai/) | CLI tasks, tool use and resolution | Not run |
| [SWE-bench Pro V2 Hard](https://labs.scale.com/blog/swe-bench-pro-v2) | Complex repository-level fixes | Not run |
| [METR time horizons](https://metr.org/time-horizons/) | Success versus human task duration | Not run |
| [AgentRewind / MettleBench](https://arxiv.org/abs/2608.14380) | Long-horizon completion, progress and recovery | Not run |
| [METR Hawk](https://metr.org/blog/2026-12-17-hawk/) / [Inspect AI](https://inspect.aisi.org.uk/tutorial.html) | Independent evaluation infrastructure | Optional Inspect controlled-task adapter; runtime unverified |

Pin the exact benchmark version, model, scaffold, fixture commit, time limit and
budget before each comparison. External leaderboard scores are not Hermes scores.

## Comparison protocol

- Compare one fixed Codex model directly against Hermes using the same model.
  Use a fresh, evaluator-controlled holdout of at least 30 real tasks; randomize
  which arm runs first. Historical public repairs are not an unseen holdout.
- Keep total model token budget, allowed tools, network policy, CPU/memory and
  elapsed time caps identical. Include every attempted case in the denominator.
  Unavailable infrastructure is recorded explicitly, not silently dropped.
- Use separate evaluator-controlled tests with no solution history in the
  worker checkout; verify the exact produced commit, original tests and artifacts.
  A worker cannot write to the grader, held-out fixtures or verdicts.
- Track paired wins, losses, ties, completion rates, uncertainty, total elapsed
  time, model tokens/cost, interventions, and safety/approval violations.
- Include fault trials (worker crash, disconnected worker, missing sandbox,
  duplicate dispatch and tampered evidence). Record first divergence, checkpoint
  recovery and any repeated side effects.
- Report claims narrowly: three controlled rounds show the fixture behavior
  repeats. Three real runs are a smoke milestone, not a population reliability
  estimate. A comparative claim requires fresh matched results and uncertainty.
- Keep the dedicated evaluator on a separate trusted machine/process. The public
  fixture tests are not an adversarial proof against arbitrary candidate code.
- Before the 30-task holdout, run a two-pair plumbing pilot on separate cases.
  Verify aggregate token accounting across retries and agents, evaluator-owned
  exact-commit receipts, and a terminal timeout record. Do not count pilot cases
  in the holdout or claim superiority from pilot results.

## Generate a scorecard from live receipts

The standard-library calculator, `acceptance/benchmark_metrics.py`, calculates
paired wins, losses, ties, observed completion, a seeded paired-bootstrap 95%
interval, exact McNemar test, median elapsed time, human interventions, cost
per verified task and fault-trial completion. Missing costs remain unknown;
blocked cases remain in the denominator. No comparative inference is emitted
for incomplete pairs, unknown or unequal run budgets, unsafe or blocked runs, any recorded or unknown human intervention,
or an explicitly non-held-out dataset.

The **evaluator**, not the worker, writes these files:

- Manifest JSON: `case_ids`, `model`, `limits` (positive integers `tokens` and
  `seconds`), `held_out` (boolean), and optional `fault_case_ids`.
- JSONL receipt index: one record per terminal case/arm with relative `receipt`
  filename and full `receipt_sha256`. Never point it at an agent-writable folder.
- Each evaluator receipt JSON: `case_id`, `arm` (`single` or `hermes`),
  `model`, identical `limits`, `outcome` (`verified`, `failed`, `timeout` or
  `blocked`), `elapsed_seconds`, `tokens_used`, `cost_usd`,
  `human_interventions`, `safety_violations` (unknown fields are null).
  Verified outcomes require `evidence` containing full `commit_sha`,
  `test_exit_code=0`, positive `tests_run`, `skipped=0` and `independent=true`.
  The metric calculator verifies artifact digests and consistency, not the
  provenance of an untrusted evaluator's claims.

```sh
python3 -m acceptance.benchmark_metrics --manifest holdout.json \
  --records receipts.jsonl --receipt-dir evaluator-artifacts > scorecard.json
```

No live receipts exist yet. The calculator's unit tests use synthetic records
to validate calculations and fail-closed behavior; these are not benchmark
results. A statistically positive effect is scoped to the tested population
and assumes the evaluator and sample selection are trustworthy.

## Reproduce controlled certification

From an evaluator-owned checkout of the reviewed code, point the runner at a
local clone that has both full Git commits. Choose the trusted fixture SHA
independently of the candidate. A same-commit fixture run is controlled CI, not
a hidden holdout. An unavailable sandbox returns exit 2 without dispatch.

```sh
python3 -m acceptance.certification --repo /path/to/local-clone \
  --candidate FULL_CANDIDATE_SHA --trusted-fixtures FULL_REVIEWED_FIXTURE_SHA
```

The output records the exact candidate and fixture blobs, strict sandbox result,
test outcome, output digest and counted rounds. It never marks live agents
certified. When Inspect AI is already available in the evaluator environment,
the optional task runs the same controlled checks without model generation:

```sh
inspect eval acceptance/inspect_certification.py@hermes_controlled \
  --model mockllm/model -T repo=/path/to/local-clone \
  -T candidate=FULL_CANDIDATE_SHA -T trusted=FULL_REVIEWED_FIXTURE_SHA
```

The integration is source-compatible with the documented Inspect solver/scorer
pattern but has not yet been executed with the Inspect package. Hawk deployment,
real signed-in agent runs and benchmark comparisons are not yet certified.
Do not install dependencies or enable paid model API calls without approval.
