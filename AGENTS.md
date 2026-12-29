# Agent instructions

For Claude, Gemini, ChatGPT and Codex working on Hermes and Agent-PMO.

## Before you start

1. Read [STATE.json](STATE.json), or [MEMORY.md](MEMORY.md), which says the same thing in prose. Quote the `state_id` when you report. Agents quoting the same id are reading the same state.
2. Check the open pull requests and the `task.*` topics. Do not start work another agent holds.
3. Claim your task: `python3 scripts/knowledge.py claim task.NAME --agent claude --claim "One sentence."` Commit the claim, and push it before you start if you may push. Other agents see it only once it is pushed.

When the owner asks for independent answers, write your records before you open STATE.json or MEMORY.md, so you don't copy another agent's conclusion.

## Record what you learn

Each finding is one file in `knowledge/records/`. Files are never edited or deleted. To change your mind, add a new record that lists the old one in `supersedes`.

```json
{
  "topic": "hub.jobs-need-token",
  "kind": "defect",
  "value": "no",
  "claim": "GET /jobs answers without the operator token.",
  "agent": "claude",
  "source": "https://github.com/jacattac314/Agent-PMO/tree/4d4a92547cb5fdbfdece5da90e2fe3e762cafb03",
  "recorded_at": "2026-12-25T21:00:00Z",
  "confidence": "high",
  "evidence": [{"check": "GET /jobs with a token configured", "result": "200", "ref": "17b9f28"}],
  "depends_on": [],
  "supersedes": []
}
```

- `topic`: reuse an existing topic when there is one. Records on the same topic are compared.
- `kind`: `requirement`, `decision`, `fact`, `defect`, `failure`, `research` or `task`.
- `value`: the shortest answer, such as `yes`, `no`, a path, a branch or a number. A different value on the same topic is a dispute. Tasks use `open`, `active`, `blocked` or `done`.
- `agent`: `claude`, `gemini` or `chatgpt` (Codex uses `chatgpt`).
- `source`: for a file here, link to a commit, not a branch. Links to a branch break when it changes or is deleted.
- `evidence`: only checks you ran yourself. Each needs what you ran, what happened, and a commit or link. Leave it empty if you ran nothing.

Save with `python3 scripts/knowledge.py add --no-build < records.json` on feature branches (commit ONLY the new `knowledge/records/*.json` file so parallel agent PRs never conflict on `STATE.json` or `MEMORY.md`; `.github/workflows/memory-sync.yml` rebuilds summaries automatically on `main`). Verify before pushing with `python3 scripts/knowledge.py check --mode pr --base origin/main`. If you can't run code or write to the repository, reply with a JSON list of records and the owner will pass it to an agent that can.

## Layered Architecture (Enforced by CI)

`tests/test_architecture_boundaries.py` enforces a strict one-way dependency DAG, zero third-party deps in `kernel`/`policy`, isolated adapters, and a 400-line file ceiling across all layered packages. Read the local `AGENTS.md` inside any layer before editing:

| Layer | Owns | Allowed `hermes.*` imports |
| :--- | :--- | :--- |
| [`hermes/kernel/`](hermes/kernel/AGENTS.md) | Sandbox, worktree, original-test swap, env sanitization, redaction, security, ledger | None (stdlib only) |
| [`hermes/policy/`](hermes/policy/AGENTS.md) | PolicyEngine, task/flag guardrails, optional Rego evaluator | `kernel` |
| [`hermes/verify/`](hermes/verify/AGENTS.md) | Anti-cheat original-test checks, offline secret scanner | `kernel`, `policy` |
| [`hermes/adapters/`](hermes/adapters/AGENTS.md) | Isolated coding-agent CLI runners (`claude`, `codex`, `gemini`, `--exec`) | `kernel`, `policy` (no cross-adapter imports) |
| [`hermes/approvals/`](hermes/approvals/AGENTS.md) | Policy-bound CLI & passkey approval gates | `kernel`, `policy` |
| [`hermes/control/`](hermes/control/AGENTS.md) | Hub, worker, router, orchestrator | `kernel`, `policy`, `verify`, `adapters`, `approvals` |
| [`hermes/cli/`](hermes/cli/AGENTS.md) | Zero-dep developer CLI (`hermes run`, `hermes verify`, `hermes status`) | Any lower layer (stdlib only) |

## The project-memory tools

Claude Code, Codex and Gemini CLI start `scripts/knowledge_mcp.py` by themselves when they open this folder, after you approve it once. It uses the same files and rules as the script, and it fills in your name and the time.

| Tool | Use |
| :--- | :--- |
| `knowledge_state` | Read the whole memory with its `state_id` |
| `knowledge_search`, `knowledge_history` | Find records by word, or read every record on one topic |
| `knowledge_record` | Save a finding |
| `task_claim` | Take a task, after checking every branch on GitHub |

The ChatGPT and Gemini apps cannot reach this server, so they read the files on GitHub.

## How much to trust a record

The script works this out. No agent can set it.

| Status | Meaning |
| :--- | :--- |
| verified | Two different agents each have evidence for the same answer |
| tested | One agent has evidence |
| reported | Nobody has shown evidence |
| disputed | Agents gave different answers. Both are kept until one shows evidence and replaces the other |

Agreement without evidence never raises the status.

## Rules

- Inside your own copy of the repository, work freely. The owner approves pushes, merges, purchases, installations and anything outside that copy. Being given a branch covers pushing to that branch only.
- Do not commit secrets, private conversations, email addresses, tailnet hostnames or addresses, or home folder paths. This repository is public.
- Do not mark your own work verified. Another agent checks it.
- Do not add a scheduler, branch or pull request when one already does the job.
- Say what is implemented, tested, proposed and blocked. Report failed checks as failed.

## Where things live

| Looking for | Go to |
| :--- | :--- |
| Current state, tasks, handoffs, defects, failed approaches, research | [MEMORY.md](MEMORY.md), generated from `knowledge/records/` |
| Architecture decisions | [adrs/](adrs/README.md) |
| Plan | [ROADMAP.md](ROADMAP.md) |
| Operating procedures | [runbooks/](runbooks/README.md) |

Usual roles, not limits: Claude does core engineering, Gemini does architecture, research and challenge, and ChatGPT does integration, testing and coordination.
