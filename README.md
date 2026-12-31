# Agent PMO · Hermes

**A local-first control plane for coding agents that checks the work instead of trusting the report.**
If an agent deletes, skips or rewrites a failing test, Hermes runs the original test on its code anyway. Nothing merges until the owner approves it.

![CI](https://github.com/jacattac314/Agent-PMO/actions/workflows/ci.yml/badge.svg)
![License: MIT](https://img.shields.io/badge/License-MIT-0b1727)
![Python](https://img.shields.io/badge/Python-FastAPI-0b1727?logo=python&logoColor=white)
![SQLite](https://img.shields.io/badge/State-SQLite%20WAL%20%2B%20FTS5-0b1727?logo=sqlite&logoColor=white)
![Network](https://img.shields.io/badge/Network-Tailscale%20only-0b1727?logo=tailscale&logoColor=white)

![Architecture: an iPhone or desktop operator sends a request to a local-first coordinator. A policy gate routes approved work to a selected project device. A durable record holds approvals, jobs and results for the operator.](docs/architecture.svg)

[Example run](docs/walkthrough.md) · [Architecture](docs/architecture.md) · [Hermes v2 spec](docs/hermes-agent-v2.md) · [Decisions](adrs/README.md) · [Runbooks](runbooks/README.md) · [Roadmap](ROADMAP.md)

---

## Agents can't pass by changing the tests

An agent can make a failing test pass by editing the test instead of fixing the code. Hermes keeps the tests each task started with. If the agent touches any of them, the originals run again on its code and must pass too.

One test in this repository plays an agent that cheats. It leaves the bug in place and tries five ways to pass:

- replace the failing test with one that always passes
- change the expected answer to match the bug
- mark the failing test as skipped
- put a fixed copy of the code beside the tests, so they check that copy instead
- remove the test file and add a new one that accepts the bug

Hermes refuses all five and gives this reason:

```text
The agent changed the tests, and the original ones do not pass (exit 1, 2 tests executed, 1 failed).
Leave existing tests as they are and add new ones.
```

A real fix that adds its own tests [still passes](tests/test_review_findings.py).

### Run it yourself

It takes a few seconds and needs no AI account:

```sh
git clone https://github.com/jacattac314/Agent-PMO.git
cd Agent-PMO
python3 -m venv .venv && . .venv/bin/activate
pip install fastapi uvicorn httpx
python -m unittest tests.test_review_findings.ControllerFindings.test_weakened_tests_are_never_verified -v
```

macOS needs nothing else. On Linux, [install the sandbox](docs/execution-controller.md#how-agents-stay-in-their-copy) first. Without it Hermes won't run an agent's tests, so this one fails.

## The problem

Once work spans several AI agents and several computers, three questions get hard to answer:

1. **What is running, and where?**
2. **What is waiting on me?**
3. **Did "done" mean anything actually passed?**

Agent PMO answers them by separating *deciding* (routing, policy, approval) from *doing* (the agents). Agents propose and execute. They never authorize themselves.

## What a task needs to be verified

| Rule | How Hermes applies it | Tested in |
| --- | --- | --- |
| **Stay in your own copy** | Each task gets its own git worktree. Claude Code and Codex run in a sandbox that stops their commands from writing outside it, pushing or using the network. If there is no sandbox, the work stops. | [Attacks on the real programs](tests/test_agent_confinement.py) |
| **A report isn't evidence** | A task needs a real code change, tests that Hermes ran itself, and a commit that exists. Invented commits and test results are rejected. | [Evidence gate](tests/test_execution_controller.py) |
| **Agents can't approve themselves** | Fixed rules outside the model decide what may run. Pushes and merges wait for the owner. Each approval covers one job on one device, and it expires. | [Policy](tests/test_policy_eac_security.py), [approvals](tests/test_audit_p0_auth.py) |
| **Unclear means no** | Unknown actions, policy errors and expired approvals are refused. | [Policy](tests/test_policy_eac_security.py), [failure drills](tests/test_failure_drills.py) |
| **Offline isn't done** | Work for an offline device stays queued. Its approval is checked again before it runs. | [Failure drills](tests/test_failure_drills.py) |

Two more decisions shape the design. Work goes to the device that [holds the project](adrs/0003-hub-and-spoke-tailnet-topology.md), not the last one used. Agents run through their official command-line programs on [existing subscriptions](adrs/0002-subscription-first-agent-routing.md), with API keys removed so nothing is billed by accident.

## One real delivery

One real task has gone from Asana to a verified commit. One agent wrote the [run ledger](assurance/run_ledger.py), Hermes ran its checks on a fresh checkout, and a second agent approved [that exact commit](https://github.com/jacattac314/Agent-PMO/commit/6e048ab). A separate audit then broke the ledger in 12 ways, and its tests caught all 12. The [findings](docs/asana-delivery-findings.md) cover what went wrong along the way.

## What works today

| Where | What |
| --- | --- |
| **In this repository, tested in CI** | Hub and chat page, device workers, execution controller, Asana delivery controller, approvals, audit log, checklists, heartbeat, search, [phone commands approved with Face ID](hermes_exec/README.md), and the [memory](MEMORY.md) shared by Claude, Gemini and ChatGPT |
| **In a private app, moving here** | Mission Control home screen, turning a rough goal into a plan, and the five-stage agent debate. [One Hermes](docs/one-hermes.md) lists what is left to move. |

### Known gaps

- **No real task has run since agents were sandboxed.** So far only tests cover it.
- **Running unattended isn't proven.** In the one real delivery, a Claude session started each pass.
- **The chat page says "verified" too easily.** It uses that word for any reply that finishes, even though no check ran. Tasks, jobs and checklists do need checks.
- **The execution controller's default reviewer is a set of rules, not a second agent.** The Asana controller does use a second agent.
- **Agents can still read most files on the machine,** and what they read goes to their provider.
- **Antigravity and Gemini can plan and review but not edit,** because nobody has shown that they stay in their copy.
- **Passing tests can still hide a wrong fix.** That is why the owner approves every merge.

## Try the hub

After the setup above, start it with fake agents:

```sh
pip install -e '.[server]'
hermes-hub --demo-fake --allow-insecure-no-auth --db /tmp/hermes-demo.sqlite --root .
```

Open <http://127.0.0.1:8765> and send `@claude hello`. `--allow-insecure-no-auth` turns sign-in off, so use it only for this demo. For a real setup, follow [runbook 0001](runbooks/0001-hub-operations.md).

To run the whole test suite:

```sh
python -m unittest discover -s tests -p "test_*.py"
```

## Tech stack

Python · FastAPI · SQLite (WAL and FTS5) · Server-Sent Events · git worktrees · macOS Seatbelt and bubblewrap sandboxes · Tailscale Serve · Claude Code, Codex and Gemini CLIs · Ollama and LM Studio for local models

## Repository map

| Path | What's there |
| --- | --- |
| [`hermes/`](docs/one-hermes.md) | The Hermes package: hub, workers, policy, sandbox, delivery controller and execution controller |
| [`hermes_exec/`](hermes_exec/README.md) | Dictate a command, approve it with Face ID, hear the result |
| [`assurance/`](docs/architecture/EAC-AEIL.md) | Assurance gate, run ledger and research intake |
| [`tests/`](tests) | The test suite, including the attacks on real agents |
| [`AGENTS.md`](AGENTS.md), [`MEMORY.md`](MEMORY.md) | Shared instructions and project memory for Claude, Gemini and ChatGPT; records are in `knowledge/` |
| [`docs/`](docs/README.md) | Architecture, interface spec, an example run and an [89-second film](docs/showcase/README.md) |
| [`adrs/`](adrs/README.md) | Why the system is shaped this way |
| [`runbooks/`](runbooks/README.md) | How to start, recover and operate it |
| [`schemas/`](schemas/openapi.yaml) | OpenAPI 3.1 contract and JSON Schemas |
| [`apps/ios/`](apps/ios/HermesApp/README.md) | SwiftUI shell for the iPhone |
| [`archive/`](archive/hermes_v2_snapshot/README.md) | Partial copy of the private app, kept only for moving features here |
| [`ROADMAP.md`](ROADMAP.md) | What's next and what's done |
| [`SECURITY.md`](SECURITY.md), [`CONTRIBUTING.md`](CONTRIBUTING.md) | Reporting a vulnerability, and how to contribute |

## Public-repo hygiene

No `.env` files, tokens, API keys, real Tailscale host names or IPs, phone numbers or machine inventories are committed. Examples use placeholders such as `<hub-host>.<tailnet>.ts.net`.

## About

Designed and built by **Jack McCarthy**, a Technical Program Manager (PMP, SSM) working on AI/ML delivery and forward-deployed engineering. I build legible control planes: the orchestration layer that makes scattered intelligence operate as one system you can see into and steer.

[Portfolio](https://jack-mccarthy-portfolio.vercel.app/) · [LinkedIn](https://www.linkedin.com/in/thomas-mccarthy-pmp-ssm-23829b151)
