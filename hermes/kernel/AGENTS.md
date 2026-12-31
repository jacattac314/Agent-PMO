# `hermes/kernel/` — Zero-Dependency Core Primitives

- **Owns:** OS sandbox wrappers (`sandbox.py`), Git worktree isolation & original-test swapping (`worktree.py`), secret/env sanitization (`env.py`), redaction (`redaction.py`), constant-time tokens (`security.py`), append-only JSONL run ledger (`ledger.py`), and bounded task packets (`packet.py`).
- **Allowed imports:** Python 3.10+ stdlib and sibling `hermes.kernel.*` modules ONLY. Never import higher layers or third-party packages.
- **Line ceiling:** <= 400 lines per module.
- **Fast check:** `python3 -m unittest tests.test_architecture_boundaries tests.test_context_packet tests.test_run_ledger -v`
