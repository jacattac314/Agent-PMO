# Security Policy

## Scope

`jacattac314/Agent-PMO` holds the **Agent PMO · Hermes** package (`hermes/`), the phone command service (`hermes_exec/`), and their architecture, decisions, runbooks and contracts. An earlier private app (`overseer/hermes_v2/`) still serves the Mission Control screen. It is not maintained here, apart from a partial copy in `archive/` that cannot run. Everything is meant to run on private hardware over a Tailscale tailnet.

## Public-Repository Hygiene Policy

The following must **never** be committed to this repository:

- `.env` files, API keys, Bearer tokens, session secrets, or private keys
- Real Tailscale hostnames (`*.ts.net`, except documented placeholders `<hub-host>.<tailnet>.ts.net` and `<worker-host>.<tailnet>.ts.net`)
- Tailscale / CGNAT IP addresses (`100.64.0.0/10`) or private LAN IPs
- Personal phone numbers, email addresses, or unredacted machine inventories
- Raw agent transcripts or unredacted execution logs

Every pull request and push to `main` is scanned automatically via `.github/workflows/ci.yml` (`gitleaks` and `scripts/check_repo_hygiene.py`).

## Reporting a Vulnerability

If you discover a security issue in the code, architecture, schemas, or operational procedures here:

1. **Do not** open a public GitHub issue with exploit details.
2. Report it privately using **GitHub Security Advisories** (`Security` → `Advisories` → `Report a vulnerability` on `jacattac314/Agent-PMO`).
3. Include a clear description of the boundary or contract affected and steps to reproduce.

Reports are acknowledged within **3 business days**, with a remediation or ADR update plan provided within **7 business days**.
