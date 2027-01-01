# `hermes/cli/` — Developer-First Zero-Dependency CLI (`hermes`)

- **Owns:** `hermes run`, `hermes verify`, `hermes graph`, `hermes packet`, and `hermes status` entrypoints wired to `pyproject.toml` `[project.scripts]`.
- **Allowed imports:** Any lower `hermes.*` layer; must stay 100% Python stdlib so `pip install -e .` works with zero external dependencies.
- **Line ceiling:** <= 400 lines per module.
- **Fast check:** `python3 -m unittest tests.test_architecture_boundaries tests.test_hermes_cli tests.test_context_packet tests.test_graph_cli -v`
