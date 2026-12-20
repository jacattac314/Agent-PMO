# Agent PMO · Hermes

![Architecture: an iPhone or desktop operator sends a request to a local-first coordinator. Policy gates route approved work to a selected project device. A durable record holds approvals, jobs and results for the operator.](docs/architecture.svg)

**A local-first control plane design for supervising AI-assisted development from a phone.** One request goes in. Hermes picks the agent and project device, puts consequential actions in front of the operator, and returns one result with evidence.

**Portfolio case study by Jack McCarthy.** This repository contains the architecture and interaction design, not a deployed runtime. No verified benchmarks or production use are claimed here.

[Example run](docs/walkthrough.md) · [Architecture decisions](docs/architecture.md) · [Open-source roadmap](docs/tooling.md)

## The problem

When work spans several AI tools and computers, it’s hard to know what’s running, what needs approval, and whether “done” means anything actually passed. Hermes separates those decisions from the agents doing the work.

| Design decision | Why it matters |
| --- | --- |
| Route by active project, not just the last device used | Work follows the checkout that owns the project; device context stays visible. |
| Check policy before dispatch | The operator approves sensitive requests. Denied, expired, or out-of-scope requests do not run. |
| Pause when a node is unavailable | Show the job as queued, not successful. Recheck scope and authorization before resuming. |
| Lead with the result and attach evidence | Report the device, outcome, and test evidence separately from the agent's explanation. |

The proposed stack is a mobile web client, a FastAPI/WebSocket coordination hub, device-local agent adapters, and SQLite for job and approval state. Voice and native lock-screen approval are extensions, not features demonstrated by this repository.
