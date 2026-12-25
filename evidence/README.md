# Verification and Audit Evidence (`evidence/`)

Reproducible, machine-readable test and audit evidence records for **Agent-PMO / Hermes**.

## Rules

1. Never fabricate test output, CI statuses, or independent reviews.
2. Every evidence file must identify the exact command executed, exit code, UTC timestamp, scope, and what remains **unverified** or **pending**.
3. Keep raw private transcripts, secrets, real Tailscale hostnames, and personal machine data out of `evidence/` (see [`SECURITY.md`](../SECURITY.md)).

## Recorded Evidence

| File | Date (UTC) | Agent | Scope | Result | Independent Review |
| --- | --- | --- | --- | --- | --- |
| [`2026-12-25-gemini-shared-knowledge-verification.json`](2026-12-25-gemini-shared-knowledge-verification.json) | 2026-12-25 | `gemini` | PR #3 shared knowledge store, MCP stdio server, and public-repo hygiene | 30/30 local unittest passed; hygiene check passed | Pending (awaiting Claude/ChatGPT) |
