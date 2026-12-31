# `hermes/adapters/` — Isolated Coding-Agent CLI Adapters

- **Owns:** Confined subprocess execution (`base.py`) and vendor-neutral argv builders (`claude`, `codex`, `gemini`, `--exec`).
- **Allowed imports:** Python stdlib + `hermes.kernel.*` + `hermes.policy.*`. Sibling adapters must NEVER import each other.
- **Line ceiling:** <= 400 lines per module.
- **Fast check:** `python3 -m unittest tests.test_architecture_boundaries tests.test_providers_antigravity_router -v`
