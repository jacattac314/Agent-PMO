# Runbooks

Step-by-step procedures for starting, verifying and recovering Agent PMO services.

| Runbook | Covers |
| :--- | :--- |
| [0001](0001-hub-operations.md) | Start, verify and recover the Hermes hub on the Mac Studio |
| [0002](0002-worker-node-bootstrap.md) | Provision the MacBook worker node and rotate `NODE_AUTH_TOKEN` |
| [0002, token rotation](0002-worker-bootstrap-and-token-rotation.md) | Bootstrap a worker for the packaged runtime and rotate its token |
| [0003](0003-failure-recovery-drills.md) | Reproducible drills for worker disconnect, quota failover, and WAL recovery |
| [0004](0004-heartbeat-pilot-operations.md) | Enable, monitor, and halt the opt-in hourly Heartbeat pilot |
| [0004, ntfy rollout](0004-heartbeat-pilot-and-ntfy-rollout.md) | Roll out ntfy alerts and the Heartbeat pilot for the packaged runtime |
| [0005](0005-asana-delivery-controller.md) | Connect an Asana project, approve deliverables, and recover the delivery controller |
| [0006](0006-remote-control-mvp.md) | Control every machine from the phone through Remote Control and SSH on the tailnet |
| [0007](0007-claude-codex-plugin.md) | Opt-in, scoped Claude Code and Codex review/repair handoff |

To add one, copy [0000-template.md](0000-template.md).
