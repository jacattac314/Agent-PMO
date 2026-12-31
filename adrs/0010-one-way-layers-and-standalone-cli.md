# 0010: One-Way Layers and a Standalone CLI

- **Status:** Accepted
- **Date:** 2026-12-31
- **Tracks:** `hermes`

## Context

Several agents work on Hermes at the same time. The same policy, sandbox, redaction and worktree code existed in more than one place, nothing stopped a low-level module from importing a high-level one, and an agent had to read much of the package to change one part. Trying Hermes on another repository also meant installing the whole hub. The owner merged the change in [PR #27](https://github.com/jacattac314/Agent-PMO/pull/27).

These layers organise the Python package. They are not the seven system layers in [Architecture](../docs/architecture.md), which describe the product from the phone down to the database.

## Decision

- `hermes/` has seven layers: `kernel`, `policy`, `verify`, `adapters`, `approvals`, `control` and `cli`. A layer may import only the layers listed for it in [AGENTS.md](../AGENTS.md).
- `kernel`, `policy` and `cli` need only the Python standard library. The one optional extra is the Rego evaluator in `policy`. Adapters never import each other. No module in a layer is longer than 400 lines.
- `tests/test_architecture_boundaries.py` enforces these rules in CI, except that it does not check the CLI for third-party imports. Each layer has its own short `AGENTS.md`.
- `hermes run` and `hermes verify` work on any Git repository without the hub. Checks run on a fresh copy of the committed work, the original tests must pass too, and a merge needs explicit approval.
- Old import paths keep working by re-exporting the code from its new place.

## Alternatives Considered

- **Keep the flat package:** nothing to move, but duplicated safety code can drift apart, and every task needs most of the package in context.
- **Add the corrective engine and OpenHands adapter first ([PR #21](https://github.com/jacattac314/Agent-PMO/pull/21)):** more features sooner, but 4,831 added lines built on the old layout. Closed, with its branch kept.

## Consequences

- **Positive:** An agent can work from one layer's rules and a small task packet. Policy, sandbox and redaction code each have one home. The CLI installs without dependencies.
- **Negative / Trade-offs:** Older modules such as `hermes/hub.py` and `hermes/router.py` are still outside the layers, so the rules do not cover them yet, and `hermes/worktree.py` still has its own worktree code beside `hermes/kernel/worktree.py`. The CLI is a second way to start agents beside the controller, so a safety rule added to one has to be added to the other.
