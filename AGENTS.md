# Agent Instructions (Bounded Context Contract)

For Claude, Gemini, ChatGPT, and Codex working on Hermes (`Agent-PMO`). Keep this file under 4 KB.

## Context Discipline (Before You Start)

1. **Do NOT load full `STATE.json` or `MEMORY.md` upfront.** Start from a bounded task packet (`python3 -m hermes.cli packet "<goal>" --layer <layer> --check "<cmd>"`), this file, and the target layer's local `AGENTS.md`.
2. **Query history only on demand:** use `python3 scripts/knowledge.py search <words>` or `rg` when answering a specific question. Before changing a file, `python3 -m hermes.cli graph impact <file>` lists what depends on it ([guide](docs/knowledge-graph.md)).
3. **One layer, small PRs:** keep each PR scoped to one layer (<=500 net lines where practical) and avoid stacks deeper than two.
4. **Fresh windows on retry:** never carry old chat transcripts across retries — start fresh with the diff and the last 100 lines of failure output.

## Layered Architecture (Enforced by CI)

`tests/test_architecture_boundaries.py` enforces a one-way DAG, zero third-party deps in `kernel`/`policy`/`cli`, isolated adapters, and a 400-line file cap. Read the local `AGENTS.md` before editing:

| Layer | Owns | Allowed `hermes.*` imports |
| :--- | :--- | :--- |
| [`hermes/kernel/`](hermes/kernel/AGENTS.md) | Sandbox, worktree, original-test swap, env sanitization, redaction, security, ledger, task packets | None (stdlib only) |
| [`hermes/policy/`](hermes/policy/AGENTS.md) | PolicyEngine, execution transition guards, task/flag guardrails, optional Rego evaluator | `kernel` |
| [`hermes/verify/`](hermes/verify/AGENTS.md) | Anti-cheat original-test checks, offline secret scanner | `kernel`, `policy` |
| [`hermes/adapters/`](hermes/adapters/AGENTS.md) | Isolated coding-agent CLI runners (`claude`, `codex`, `gemini`, `--exec`) | `kernel`, `policy` (no cross-adapter imports) |
| [`hermes/approvals/`](hermes/approvals/AGENTS.md) | Policy-bound CLI & passkey approval gates | `kernel`, `policy` |
| [`hermes/control/`](hermes/control/AGENTS.md) | Hub, worker, router, orchestrator | `kernel`, `policy`, `verify`, `adapters`, `approvals` |
| [`hermes/cli/`](hermes/cli/AGENTS.md) | Zero-dep CLI (`hermes run`, `hermes verify`, `hermes packet`, `hermes status`) | Any lower layer (stdlib only) |

## Recording Findings Without PR Conflicts

- Feature branches write append-only records only: `python3 scripts/knowledge.py add --no-build < records.json`.
- Never edit generated `STATE.json` or `MEMORY.md` on a PR branch; verify with `python3 scripts/knowledge.py check --mode pr --base origin/main`.
- Generated summaries on `main` are rebuilt only under explicit owner approval (no auto-push workflow).

## Required Checks Before Submitting

```bash
python3 scripts/check_repo_hygiene.py
python3 -m unittest tests.test_architecture_boundaries tests.test_context_packet tests.test_durable_execution_gate tests.test_hermes_cli tests.test_router_verification -v
python3 scripts/knowledge.py check --mode pr --base origin/main
```

## Invariants

- **Owner-only approval:** No agent merges, pushes to `main`, spends money, or installs software without explicit owner approval.
- **Public repository:** Never commit secrets, real tailnet hostnames/IPs, private paths, or private transcripts.
- **Evidence before claims:** Never mark your own work verified; report failed checks as failed.
- **Where docs live:** [adrs/](adrs/README.md) · [runbooks/](runbooks/README.md) · [ROADMAP.md](ROADMAP.md)
