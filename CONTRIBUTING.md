# Contributing to Agent PMO

Thank you for contributing to `Agent-PMO`. This repository is the public source of truth for **Hermes Agent v2** architecture, interface contracts, Architecture Decision Records (ADRs), and operational runbooks.

## Repository Conventions

| Path | Purpose |
| :--- | :--- |
| `docs/` | Architecture overviews, interface specs, walkthroughs, and tooling evaluations |
| `schemas/` | Machine-readable OpenAPI 3.1 and JSON Schema contracts |
| `adrs/` | Numbered Architecture Decision Records (`NNNN-short-kebab-title.md`) |
| `runbooks/` | Step-by-step operational and recovery procedures (`NNNN-short-kebab-title.md`) |
| `ROADMAP.md` | Cross-track backlog (`hermes`, `tri-chat`, `voice`, `pmo`) |

## Proposing an ADR

1. Copy [`adrs/0000-template.md`](adrs/0000-template.md) to `adrs/NNNN-short-kebab-title.md` using the next sequential number.
2. Fill in **Context**, **Decision**, **Alternatives Considered**, and **Consequences**.
3. Add a row to [`adrs/README.md`](adrs/README.md).

## Adding or Updating a Runbook

1. Copy [`runbooks/0000-template.md`](runbooks/0000-template.md) to `runbooks/NNNN-short-kebab-title.md`.
2. Include **Purpose**, **Prerequisites**, **Procedure**, **Verification**, and **Rollback / Recovery**.
3. Add a row to [`runbooks/README.md`](runbooks/README.md).
4. Update `Last Verified` only after walking through the procedure end-to-end.

## Local Checks Before Opening a PR

Run the repository hygiene and index integrity check locally:

```bash
python3 scripts/check_repo_hygiene.py
```

If you modify `schemas/openapi.yaml` or `schemas/*.json`, validate them before pushing:

```bash
python3 -m pip install openapi-spec-validator jsonschema pyyaml
openapi-spec-validator schemas/openapi.yaml
```

All pull requests must pass the CI workflow (`.github/workflows/ci.yml`), including Markdown linting, link checking, secret/Tailnet hygiene scanning, and schema validation.
