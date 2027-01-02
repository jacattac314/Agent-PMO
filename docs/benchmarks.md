# Hermes benchmark scorecard

Baseline: January 1, 2027. This scorecard separates software checks, controlled
workflows and live agent performance. Never treat a passing fixture, a reported
claim, a skipped test or a blocked execution as a completed live task.

## Current evidence

| Metric | Latest verified result | Target |
| --- | --- | --- |
| Linux regression suite | 339 passed / 341 cases; 2 skipped | All applicable tests pass |
| macOS runner | Cancelled twice before tests | Passing native execution suite |
| Controlled certification rounds | 0/3; strict sandbox unavailable locally | 3/3 independent fixture rounds |
| Unattended live intake-to-delivery | 0/3 certified | 3 consecutive real runs |
| Historical benchmark references | 30/30 old-fail / known-fix-pass | Development regression coverage |
| Fresh paired live tasks | 0/30 executed | 30 matched tasks minimum |
| Verified completion uplift | Not measured | Positive paired effect with uncertainty |
| Cost per verified task | Not measured | No worse at equal budget |
| Human interventions / task | Not measured | Fewer than single-agent baseline |
| Fault recovery rate | Controlled tests only | Measured across live fault trials |

Linux evidence: [controller CI job](https://github.com/jacattac314/Agent-PMO/actions/runs/53194507673/job/164737442103)
on the documentation PR; code baseline `69e7351820d1194dec2d967fcd01141a9cb94696`.
A separate local reproduction ran 351 tests and recorded 21 failures, 8 setup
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
