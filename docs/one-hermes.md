# One Hermes

[Back to the overview](../README.md)

Hermes had grown into about ten separate copies. This branch makes `hermes/` the only Hermes package in Agent-PMO and records where every other copy went.

## Where each copy went

| Copy | Where it was | What happened |
| :--- | :--- | :--- |
| `hermes/` (v2.1 control plane, delivery controller, OSS upgrades) | `feat/oss-plugin-upgrades`, which already contained `hermes/full-platform-v2` (PR #5) | **Kept as the one package.** The branch starts here. |
| Delivery progress fixes | `claude/gracious-dijkstra-54p9qg` | Merged (2 commits: progress gate and task checks). |
| Assurance gate, history, research intake | `architecture/antigravity-v1-2` | Merged. The newer typed `assurance/` code from the OSS branch was kept; the research intake and its tests were added. All 18 assurance tests pass. |
| `hermes_controller/` (execution controller, watchdog, intakes) | `feat/hermes-execution-controller` | **Moved to `hermes/execution/`.** Run it with `python3 -m hermes.execution`. Its database file name is unchanged. One test only passed with Antigravity installed; that is fixed. |
| `hermes_v2/` Mission Control UI | `main` | Moved to `hermes/static/mission_control/`. Not served yet: the endpoints it calls still have to be ported (see below). |
| `hermes_v2/ios/HermesApp` | `main` | Moved to `apps/ios/HermesApp/`, with the hub address read from `Info.plist` instead of a real hostname. |
| `hermes_v2/` Python | `main` | Moved to `archive/hermes_v2_snapshot/`. It is a partial copy of the private app: `app_main.py` imports `chat_engine`, `events`, `protocol` and other modules that were never committed, so it cannot run from this repository. Kept only as a reference for porting. |
| `hermes_policy.py` | `hermes/runtime-foundation` | Not brought in. `hermes/policy.py` replaces this reference state machine. |
| `aeil/` runner | `aeil/model-y-runner` | Not brought in. It is a CAD job runner for a separate project, not Hermes; it belongs in its own private repository. |
| Real hostname removal | `fix/remove-tailnet-hostname` | Merged. |
| Jobs and approvals auth fix | `claude/pr5-jobs-auth` | Merged. |

## Older public repositories

These are earlier versions of the same router. Nothing in them is needed by `hermes/`. Archiving them on GitHub, with a line pointing here, would leave one place to look. They have not been changed.

| Repository | What it was |
| :--- | :--- |
| `Hermes-3` | Hermes 2.0 workflow runner on LM Studio |
| `Hermes-X` | Local Hermes proxy and browser client with an OpenAI fallback |
| `Hermes-Hybrid-` | Router that classifies with a local Hermes 3 model, with ChromaDB memory |
| `Local-Hermes-with-OpenAI-fallback` | Browser simulator for local-first routing |
| `freellmapi-Hermes-agent-` | OpenAI-compatible gateway over free-tier providers |
| `hermes-dashboard` | Express dashboard reading Airtable and a local log |
| `AgentFactory` (its `hermes/` folder) | Agent generator with its own Hermes runtime |

## What is left for stage 2

1. **Port Mission Control to `hermes/hub.py`.** The page calls `/goals/clarify`, `/goals/runs` (and its stream), `/heartbeat/queue` and `/heartbeat/queue/reorder`, `/projects/{project}/steer`, `/projects/{project}/heartbeat`, and `/proposals/{id}/approve` and `/discard`. The hub already has `/chat/events`, `/chat/voice`, worktree merge and discard, and per-project heartbeat. The logic to port is in `archive/hermes_v2_snapshot/heartbeat.py` (`clarify_goal`, `plan_project_from_spec`) and `app_main.py`.
2. **Remove the overlap inside `hermes/`.** `hermes/execution/` still has its own versions of these, which should become one each:

   | In `hermes/execution/` | Also in `hermes/` |
   | :--- | :--- |
   | `policy.py` | `policy.py`, `opa_policy.py` |
   | `worktrees.py` | `worktree.py` |
   | `evidence.py` | `aeil.py`, `verification.py` |
   | `db.py` | `storage.py`, `run_log.py` |
   | `agents.py` | `providers.py`, `antigravity_adapter.py` |
   | `controller.py` | `controller.py` (delivery controller) |

   The unique parts worth keeping are the stall watchdog, Antigravity stream-json heartbeats with conversation continuity, the read-only JSON-schema auditor, and the radar and Project Exodus intakes.
3. **Switch the Mac Studio from the private `hermes_v2` app to `hermes/`** once Mission Control is ported, then delete `archive/hermes_v2_snapshot/`.

For the complete 68-module `KEEP` / `REPLACE` / `ADAPT` / `CONSOLIDATE` / `DEPRECATE` disposition register and upstream audit (`OpenHands`, `AI-Scientist-v3`, `AI-Scientist-v2`, `co-scientist`), see [Consolidation & Migration Register](architecture/CONSOLIDATION-AND-MIGRATION-REGISTER.md) and [ADR 0010](../adrs/0010-reuse-before-build-and-corrective-aeil.md).

## Tests

`python3 -m unittest discover -s tests -p "test_*.py"` runs 301 tests (before the 2026-12-28 additions: `test_openhands_adapter.py`, `test_corrective_execution.py`, `test_experiment_harness.py`). Without FastAPI installed, the modules that import `hermes.hub` cannot load. The agent sandbox tests skip any program that is not installed. CI installs everything and runs all of them, and it repeats the sandbox tests on macOS.
