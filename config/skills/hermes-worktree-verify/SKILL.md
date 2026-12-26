---
name: hermes-worktree-verify
description: Verify changes inside an isolated Hermes git worktree before requesting operator Approve & Merge. Use across Claude Code, Codex CLI, Gemini CLI, and local Qwen3 runs.
---

# Hermes Worktree Verification Playbook

Follow these deterministic steps whenever editing code inside a Hermes-managed worktree:

1. **Stay inside the active worktree.** Never read or write files outside the assigned project worktree (`ALLOWED_PROJECT_ROOTS`) and never access `~/.ssh`, `~/.aws`, `~/.hermes_node_token`, or `.env*`.
2. **Run operator-configured checks before reporting completion.** Invoke `run_project_checks` (or the project's configured check command) and inspect full test counts. Never weaken, skip, or delete assertions to make a failing check pass.
3. **Check diff and merge cleanliness.** Run `worktree_diff_status` to confirm minimal, scoped changes and verify there are no merge conflicts against the base branch and no leaked credentials.
4. **Never self-authorize merges or pushes.** Under ADR 0004, merging to `main`, pushing to a remote, or deploying always requires explicit operator approval on the Hermes control plane. Report concise, evidence-backed results (tests passed, files touched, unresolved risks) and stop for operator approval.
