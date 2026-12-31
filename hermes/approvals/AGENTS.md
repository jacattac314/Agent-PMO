# `hermes/approvals/` — Policy-Bound Human Approval Gate

- **Owns:** Explicit human approval binding (`gate.py`) for terminal and passkey/Face ID merges. Agents never approve themselves.
- **Allowed imports:** Python stdlib + `hermes.kernel.*` + `hermes.policy.*`.
- **Line ceiling:** <= 400 lines per module.
- **Fast check:** `python3 -m unittest tests.test_architecture_boundaries tests.test_hermes_cli -v`
