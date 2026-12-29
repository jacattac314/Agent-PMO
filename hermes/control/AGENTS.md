# `hermes/control/` — Control Plane Services (Hub, Worker, Router, Orchestrator)

- **Owns:** Optional server/daemon orchestration built atop lower layers.
- **Allowed imports:** `hermes.kernel`, `hermes.policy`, `hermes.verify`, `hermes.adapters`, `hermes.approvals`. Never import `hermes.cli`.
- **Line ceiling:** <= 400 lines per module.
- **Fast check:** `python3 -m unittest tests.test_architecture_boundaries tests.test_router_verification -v`
