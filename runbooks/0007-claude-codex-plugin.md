# Runbook: Claude Code and Codex handoff

- **Owner / Track:** Hermes operator
- **Target Host(s):** authorized development node
- **Status:** opt-in interactive integration; live plugin installation and execution unverified

## Purpose

Reuse [OpenAI's official Claude Code plugin](https://github.com/openai/codex-plugin-cc) for an independent critique or supervised repair. Claude can implement, Codex can challenge, and a different agent can check Codex's repair. Hermes remains the authority for scope, approvals and evidence.

## Prerequisites

- Use an already-authorized isolated Hermes task worktree and its exact base and committed head.
- The operator must approve plugin installation separately, if required. Do not install as part of a job or switch to paid API usage.
- Once explicitly approved, use the upstream setup instructions in an interactive Claude Code session. Confirm readiness through the upstream setup command. No plugin has been installed by this change.
- Keep the existing confined noninteractive Claude and Codex adapters unchanged; do not weaken their settings restrictions to load a plugin. No automatic nested dispatch, additional scheduler, or provider fallback.

## Procedure

1. Check shared [project memory](../MEMORY.md) and claim the task. Commit the candidate and run the original regression suite.
2. Generate a pinned, non-executing handoff from the repository root:

   ```bash
   python3 -m hermes.claude_codex <task-worktree> \
     --base <full-base-sha> --head <full-head-sha> --worker claude \
     --plugin-ready --operation adversarial-review
   ```

   Omit the readiness flag until the operator verifies the installed plugin.
   The planner rejects the primary checkout, dirty or stale heads, empty ranges, non-Hermes branches and Codex self-review.

3. Review the exact proposed command and approved worktree. The operator authorizes execution separately. Use the plugin only in an interactive Claude Code session scoped to that worktree; if confinement cannot be established, use Hermes' existing isolated independent-review route instead.
4. Use the plugin's status and result commands to inspect the actual run. Record the provider, task/run identifier, pinned base/head and the findings, without secrets or private paths. Treat a model's result as advice, not proof of completion.
5. If a defect is reproducible, let the authorized implementer fix it; a supervised rescue is an alternative, requiring separate write approval. A rescue makes Codex the implementer. A fresh review from a different family and rerun of the original tests are mandatory. Use the fresh-session option for a new authorized rescue rather than assuming resumed permissions change.
6. Submit the normal Hermes evidence bundle: actual diff, executed test results, commit and independent audit. Owner approval remains the gate for merging. Return the implementation result and residual risks to the shared project memory.

## Verification

- Run `python3 -m unittest tests.test_claude_codex -v`.
- Run `python3 scripts/knowledge.py check` and repository hygiene checks.
- On an authorized node, separately demonstrate a real read-only plugin review against the pinned snapshot; confirm no unrelated files changed, the actual plugin run result was read, and independent review evidence is attached to the task. Until then this is a tested handoff planner, not a live transport.
- A blocked or missing provider must remain blocked; it must not falsely mark the job completed.

## Rollback / recovery

Cancel the plugin job through the upstream cancel command, preserve its result, and revalidate the approved scope and current commit before retrying. Do not enable weaker sandbox settings, write outside the worktree, or bypass the Hermes review gate.
