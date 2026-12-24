---
name: hermes-pr-triage
description: Read-only GitHub PR and CI check failure triage for mobile operator queries ("What failed on PR #N?").
---

# Hermes Read-Only PR Triage Playbook

Use this playbook when triaging pull requests or CI check failures from the Hermes mobile control plane:

1. **Start strictly read-only.** Call `get_pr_checks` (or the read-only `github-mcp-server` with `--read-only --lockdown-mode`) to retrieve the PR head SHA, failed check runs, and direct source URLs.
2. **Lead with the exact failure and link.** State which check failed, the root-cause error line, and the direct GitHub check URL before summarizing hypotheses.
3. **Cross-reference local memory when helpful.** Use `search_hermes_memory` to check whether a similar failure or ADR constraint already exists in the project's history.
4. **Propose next action, do not mutate GitHub.** Never trigger workflows, post PR comments, or merge PRs unless the operator explicitly approves a scoped write job through the Hermes policy gate.
