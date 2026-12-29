# `hermes/policy/` — Deterministic Policy Gate Outside the Model

- **Owns:** `PolicyEngine`, `Decision`/`State`/`Job` (`engine.py`), task & CLI flag guardrails (`guardrails.py`), and optional Rego v1 evaluation (`rego.py`).
- **Allowed imports:** Python stdlib + `hermes.kernel.*` ONLY (`regopy` is allowed strictly as an optional import inside `rego.py`).
- **Line ceiling:** <= 400 lines per module.
- **Fast check:** `python3 -m unittest tests.test_architecture_boundaries tests.test_policy_eac_security -v`
