# `hermes/verify/` — Independent Verification & Anti-Cheat Gate

- **Owns:** Sandboxed check execution + original-test re-verification (`checks.py`) and strictly offline secret scanning (`secret_scan.py`).
- **Allowed imports:** Python stdlib + `hermes.kernel.*` + `hermes.policy.*`.
- **Line ceiling:** <= 400 lines per module.
- **Fast check:** `python3 -m unittest tests.test_architecture_boundaries tests.test_hermes_cli -v`
