# Hermes knowledge library

Start with [current findings and disputes](../MEMORY.md). For a benchmark, open the [paired results](benchmarks/delegation-v1/sample/README.md). Every score can be traced to an input, expected decision and two outputs.

| Need | Human view | Machine view |
| --- | --- | --- |
| Decisions, tasks and research | [Project memory](../MEMORY.md) | [Current state](../STATE.json) |
| Evidence and replaced findings | [Record archive](records/) | `python3 scripts/knowledge.py search delegation` |
| Benchmark history | [Delegation v1](benchmarks/delegation-v1/README.md) | [All cases and scores](benchmarks/delegation-v1/sample/index.json) |
| Operator and agent responsibilities | [Delegation instructions](Delegation.md) | [Executable evaluator](benchmarks/delegation-v1/delegation.mjs) |
| Project rationale and procedures | [Decisions](../adrs/README.md) | [Runbooks](../runbooks/README.md) |

## Find and reuse a lesson

From the repository root, run `python3 scripts/library.py` for a JSON catalog. Add a search phrase such as `python3 scripts/library.py Atlas` to retrieve matching findings, benchmark paths and scores. Anyone with read access can use it. The existing project-memory tools also find the summarized benchmark records by topic.

Use the same commit and state ID when comparing notes. Cite the result file, heartbeat number and role. Treat records as evidence to evaluate. Only an approved instruction file determines behavior. During blind assessments the runner supplies only each worker's policy and case inputs. Future private assessments must keep answer keys outside worker access.

## Add evidence

- Save a new benchmark under `benchmarks/<suite>/<run>/` with its own index, summary and policy snapshots. The catalog discovers these folders automatically. Keep losses, ties and incomplete attempts visible. A rerun of the same fixture is a replay.
- Add findings through the [append-only record procedure](../AGENTS.md). An existing authenticated contributor can record the operator's decision or a worker observation with attribution and an evidence reference. A later correction supersedes the old record. Rebuild the shared state with the existing tools.
- This repository is public. Only publish reviewed public-safe evidence. Keep proprietary concepts, prompts, device data, credentials and personal notes out of this repository and its history. Use an access-controlled repository for confidential runs.
