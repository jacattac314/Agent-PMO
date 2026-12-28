# Hermes Architecture Consolidation, Research Audit, and Migration Register

[Back to System Architecture](HERMES-SYSTEM.md) · [ADR 0010](../../adrs/0010-reuse-before-build-and-corrective-aeil.md) · [One Hermes](../one-hermes.md)

Last audited: `2026-12-28` on branch `feat/aeil-corrective-consolidation` (base `main` at `41af019`, initial shared-memory state `111a12fea7ed`).

> **Disclosure boundary:** No private invention-engine internals, secrets, tailnet addresses, or private transcripts are recorded in this public repository. All pilot experiments run offline at `$0` marginal cost with `pilot_only=True`.

## 1. External Implementation Audit (Exact Upstream SHAs)

| Upstream Source | Branch & Audited Commit SHA | License | Key Source Files Audited | Dependencies & Python Compatibility | Security Risks & Cost Impact | Consolidation Verdict |
| :--- | :--- | :--- | :--- | :--- | :--- | :--- |
| [OpenHands/OpenHands](https://github.com/OpenHands/OpenHands) | `main` @ `0451ea0a9d616bdd23297fc439e4b4eed999dc8a` (2026-12-28) | `MIT` | `package.json` (`@openhands/agent-canvas` v1.60.0) | Node `>=24`, React Router 8.5, Electron, Monaco, Xterm, `@openhands/typescript-client` 1.73.1 | Duplicates Mission Control PWA; lacks WebAuthn exact-command passkey flow (`hermes_exec/`); heavy desktop runtime | **SKIP / DO NOT ADOPT UI** |
| [OpenHands/software-agent-sdk](https://github.com/OpenHands/software-agent-sdk) | `main` @ `de083aaac0ffa744f25bca5ff09adcd10b892a57` (2026-12-28) | `MIT` | `openhands-sdk/pyproject.toml` (`1.73.1`), `openhands-sdk/openhands/sdk/__init__.py` (`Agent`, `AgentBase`, `LLM`, `Conversation`, `LocalConversation`, `RemoteConversation`, `MCPClient`), `openhands-workspace/pyproject.toml` | `requires-python >=3.12` (incompatible as mandatory dep with Hermes `>=3.10` / CI Python 3.11); pulls `litellm>=1.108.3,<1.109`, `fastmcp>=4.2.0,<5`, `fakeredis[lua]`, `pydantic>=2.14.4`, `lmnr`, `tree-sitter-bash` | `litellm` risks metered API billing unless `clean_env()` + loopback endpoints are enforced; default `LocalConversation` workspace execution is unrestricted unless wrapped by `PolicyEngine` + `SandboxPolicy` | **ADAPT (opt-in)** via [`hermes/openhands_adapter.py`](../../hermes/openhands_adapter.py) + extra `openhands` (`python_version >= '3.12'`); `$0` local default (`ollama/qwen3:30b`) |
| [OpenHands/automation](https://github.com/OpenHands/automation) | `main` @ `2aa4d260ede8669b4b69a3c961ccf07594187c1b` (2026-12-25) | `MIT` | `pyproject.toml`, `openhands/automation/{scheduler.py,dispatcher.py,watchdog.py,db.py,webhook_router.py,runtime_policy.py}` | `asyncpg`, `cloud-sql-python-connector`, `boto3`, `google-cloud-storage`, `alembic`, `sqlalchemy[asyncio]`, `croniter`, `slack-sdk`, `litellm` | Competing cron scheduler and Postgres/Cloud SQL system of record; violates ADR 0002, ADR 0003, and single-scheduler rule; cloud ops cost | **REJECT RUNTIME** (keep Hermes single SQLite WAL scheduler & watchdog) |
| [SakanaAI/AI-Scientist-v3](https://github.com/SakanaAI/AI-Scientist-v3) | `main` @ `6cb3a076d0e56f2e16339cf85f8ea8a9ecc8b742` (2026-12-28) | `Apache-2.0` | `pyproject.toml` (`agentic-scientist==0.1.0`), `src/orchestrator/{state.py,rubrics.py,paper_data_ablation.py,paper_evidence_audit.py}`, `src/final_evaluation/{runner.py,candidate_broker.py}`, `src/variants_pipeline/` | `requires-python >=3.11`; `pandas`, `matplotlib`, `numpy`, `scipy`, `hydra-core`, `omegaconf`, `scholarly==1.7.11`, `pypdf` | Upstream `README.md` documents headless `--allow yolo` coding-agent execution with inherited API keys (critical security & spend risk); requires Docker runtime | **ADAPT METHODOLOGY ONLY** in [`hermes/experiment_harness.py`](../../hermes/experiment_harness.py) (forbid `--allow yolo` and API key inheritance) |
| [SakanaAI/AI-Scientist-v2](https://github.com/SakanaAI/AI-Scientist-v2) | `main` @ `e248f3b4cc49bf583d675087da232282754b1bdc` (2026-12-09) | `NOASSERTION` (Responsible AI Source Code License v1.1, Sec. 3.2 restrictions) | `LICENSE`, `requirements.txt`, `launch_scientist_bfts.py`, `ai_scientist/treesearch/` | `anthropic`, `openai`, `boto3`, `wandb`, `transformers`, `torch`-class stack | **Non-OSI license incompatible with MIT copying**; metered APIs; prior `chktex` shell-injection bug (PR #139) | **DO NOT VENDOR OR DEPEND** (clean-room tree search grounded in ToT/LATS) |
| [razor-ai/co-scientist](https://github.com/razor-ai/co-scientist) | `main` @ `cc4d55142e65970ac8ae43a3cbb0635c8dc1cc51` (2026-05-28) | `Apache-2.0` | `pyproject.toml`, `co_scientist/agents/{generation.py,reflection.py,ranking.py,evolution.py,proximity.py,metareview.py,supervisor.py}`, `co_scientist/orchestrator/{elo.py,events.py,termination.py}` | `anthropic`, `openai`, `voyageai`, `faiss-cpu`, `scikit-learn`, `aiosqlite`, `fastapi` | Unmaintained third-party reimplementation (2 stars); metered LLM/embedding SDKs; duplicate `aiosqlite` supervisor queue | **ADAPT METHODOLOGY ONLY** in [`hermes/corrective.py`](../../hermes/corrective.py) (zero-dep blind generation, proximity, reflection, tournament tie-break, failure evolution) |

## 2. Foundational Research Matrix (Demonstrated Findings vs Hermes Design)

Benchmark results in cited papers do **not** generalize directly to Hermes without local controlled measurement.

| Source | Verified Paper / Doc Identifier | Experimentally Demonstrated in Source | Proposed / Implemented Hermes Design Decision |
| :--- | :--- | :--- | :--- |
| Tree of Thoughts (Yao et al., 2023) | `https://arxiv.org/abs/2305.10601` (NeurIPS 2023) | Multi-path thought exploration, self-evaluation, and backtracking raised Game of 24 success from 4% (CoT) to 74% with GPT-4. | Clean-room 3-option generation and `FAILED -> NEXT_ELIGIBLE_OPTION -> EXECUTING` backtracking in [`hermes/corrective.py`](../../hermes/corrective.py). |
| Reflexion (Shinn et al., 2023) | `https://arxiv.org/abs/2303.11366` (v4, Oct 2023) | Verbal feedback stored in episodic memory lifted GPT-4 HumanEval pass@1 from 80% to 91% without weight updates. | Persistent `failed_approaches` table storing `hypothesis_fingerprint` and rejection reason; blocks repeating failed hypotheses without changed root cause. |
| Language Agent Tree Search (Zhou et al., 2023) | `https://arxiv.org/abs/2310.04406` (v3, Jun 2024) | Integrating planning, environmental feedback, MCTS, and reflection reached 92.7% pass@1 on HumanEval (GPT-4) and 75.9 avg on WebShop (GPT-3.5). | Interleave bounded option ranking with real execution/test feedback rather than open-loop planning. |
| ReAct (Yao et al., 2022) | `https://arxiv.org/abs/2210.03629` (ICLR 2023) | Interleaving reasoning traces with external API/environment actions reduced hallucination and improved ALFWorld (+34%) and WebShop (+10%) success rates. | Require non-empty `ToolInvocationRecord` and functional file diff before `EXECUTING -> TESTING`; forbid ending iterations at `PROPOSED`/`RANKED`. |
| Self-Refine (Madaan et al., 2023) | `https://arxiv.org/abs/2303.17651` (v2, May 2023) | Iterative single-LLM self-feedback improved outputs by ~20% absolute across 7 tasks. | **Partial adoption only:** Hermes *rejects* single-model self-feedback as terminal verification and enforces cross-family independent review (`gpt`/`codex` normalized to `openai`). |
| AutoGen (Wu et al., 2023) | `https://arxiv.org/abs/2308.08155` (v2, Oct 2023) | Structured multi-agent conversations combining LLMs, tools, and human inputs solve diverse coding/OR/QA tasks. | Role separation (`implementer` vs independent `auditor`) and structured blind proposal handoffs through [`hermes/eac.py`](../../hermes/eac.py) without adding AutoGen as a runtime dependency. |
| SWE-agent (Yang et al., 2024) | `https://arxiv.org/abs/2405.15793` (v3, Nov 2024) | Tailored agent-computer interfaces (ACI) reached 12.5% pass@1 on SWE-bench and 87.7% on HumanEvalFix. | Mode-scoped tool allowlists (`PLAN_TOOL_ALLOWLIST` vs `EXECUTE_TOOL_ALLOWLIST`) in [`hermes/openhands_adapter.py`](../../hermes/openhands_adapter.py). |
| SWE-bench (Jimenez et al., 2023) | `https://arxiv.org/abs/2310.06770` (ICLR 2024) | Real GitHub issue benchmark (2,294 Python tasks across 12 repos) showed Claude 2 solved 1.96% baseline; highlights executable test grading. | Enforce real runner exit codes and parsed runner counts (`parse_test_count`) >= `baseline_test_count` in `TestVerificationEvidence`. |
| Co-Scientist (Gottweis et al., 2025/2026) | `https://arxiv.org/abs/2502.18864` (*Nature* `10.1038/s41586-026-10644-y`) | Multi-agent generation, reflection, proximity, tournament ranking, evolution, and meta-review yielded AML drug repurposing candidates validated in vitro. | Clean-room Generation, Proximity (`are_options_materially_distinct`), Reflection (hard security/auth/privacy/`$0` gates), weighted Ranking + pairwise tournament tie-break, and Evolution. |
| The Agentic Scientist (Lange et al., 2026) | `https://arxiv.org/abs/2610.18933` (Oct 2026) | Distributed orchestration with baselines, ablations, rubric checks, and sealed final evaluation produced an ALIFE 2026 accepted paper; ablations point to orchestration driving reliability. | Controlled 3-arm pilot evaluation harness (`A_baseline_aeil`, `B_three_option_select`, `C_full_corrective_aeil`) in [`hermes/experiment_harness.py`](../../hermes/experiment_harness.py). |
| Effective Harnesses for Long-Running Agents (Anthropic, Nov 2025) | `https://www.anthropic.com/research/effective-harnesses-for-long-running-agents` | Engineering findings on discrete context windows: initializer + JSON feature checklist + git progress logs + end-to-end checks prevent one-shot collapse and premature victory. | Durable SQLite checkpoints, SHA-256 `manifest.sha256`, clean commit tracking, and strict anti-premature-completion gates. |
| Temporal Durable Execution | [docs.temporal.io/durable-execution](https://docs.temporal.io/durable-execution) | Architectural specification distinguishing transient failures, permanent failures, and negative results, with event-history replay avoiding duplicate side effects. | SQLite WAL transition log (`corrective_transitions`), atomic `BEGIN IMMEDIATE` leases with fencing `epoch`, and `recover_interrupted()` without installing Temporal server/Postgres. |

## 3. Complete Hermes Module Disposition & Migration Register (68 Python Modules + Archive)

Zero existing modules are deleted in this consolidation step; rollback compatibility is preserved until Stage-2 replacements pass equivalent regression, security, and integration checks.

### `hermes/` Core Runtime (40 modules)

| Module | Disposition | Target / Rationale | Acceptance Test Required Before Change |
| :--- | :--- | :--- | :--- |
| `hermes/__init__.py` | **KEEP** | Package entrypoint | Existing suite |
| `hermes/aeil.py` | **ADAPT** | Extended with backward-compatible `corrective_hook`; retains SHA-256 manifests and locks | `tests/test_aeil_and_assurance.py` + `tests/test_corrective_execution.py` |
| `hermes/antigravity_adapter.py` | **KEEP** | Optional fail-closed `agy` CLI adapter (`live_verified=False`) | `tests/test_providers_antigravity_router.py` |
| `hermes/checklist.py` | **KEEP** | Evidence-backed per-project checklist engine | `tests/test_worktree_checklist_heartbeat.py` |
| `hermes/connect.py` | **KEEP** | Interactive Mac Asana setup helper | Manual setup verification |
| `hermes/contract.py` | **ADAPT** | Delivery contract parser and standing approval rules; uses centralized `is_agent_actor()` | `tests/test_pmo_delivery.py` |
| `hermes/controller.py` | **CONSOLIDATE** | Canonical delivery controller; absorb unique stall watchdog & intake hooks from `hermes/execution/controller.py` in Stage 2 | `tests/test_pmo_delivery.py` + `tests/test_execution_controller.py` |
| `hermes/corrective.py` | **KEEP (NEW)** | Mandatory corrective AEIL state machine, 3-option gate, Co-Scientist ranking, fenced leases & atomic `failed_approaches`, crash recovery | `tests/test_corrective_execution.py` |
| `hermes/dag_planner.py` | **KEEP** | Conflict-free parallel wave planner (`graphlib` + AST imports) | `tests/test_oss_plugin_upgrades.py` |
| `hermes/dispatcher.py` | **KEEP** | Hub-to-worker `node_id` idempotent dispatch + offline queue | `tests/test_dispatch_verification.py` |
| `hermes/durable.py` | **KEEP** | Optional DBOS SQLite checkpoint bridge (isolated `hermes_dbos.sqlite`) | `tests/test_oss_plugin_upgrades.py` |
| `hermes/eac.py` | **ADAPT** | Blind proposal commitment, challenge, deterministic verdict; uses centralized `normalize_agent_family()` | `tests/test_policy_eac_security.py` |
| `hermes/events.py` | **KEEP** | SSE broadcaster with `Last-Event-ID` replay | `tests/test_pwa_and_http_contracts.py` |
| `hermes/experiment_harness.py` | **KEEP (NEW)** | Zero-dependency 30-task controlled A/B/C pilot harness | `tests/test_experiment_harness.py` |
| `hermes/github_readonly.py` | **KEEP** | Strictly read-only GitHub PR/CI status reader | `tests/test_voice_ntfy_github_e2e.py` |
| `hermes/heartbeat.py` | **KEEP** | Sole opt-in hourly Heartbeat scheduler (no duplicate scheduler permitted) | `tests/test_worktree_checklist_heartbeat.py` |
| `hermes/hub.py` | **ADAPT** | FastAPI control plane hub (`:8765` / Tailscale `:8443`); Mission Control port target; uses `is_agent_actor()` | `tests/test_pwa_and_http_contracts.py` + `tests/test_audit_p0_auth.py` |
| `hermes/mcp_hub.py` | **KEEP** | Policy-gated local MCP tool gateway | `tests/test_oss_plugin_upgrades.py` |
| `hermes/notifications.py` | **KEEP** | Redacted deduped alerts (`ntfy`, macOS, Windows) | `tests/test_voice_ntfy_github_e2e.py` |
| `hermes/opa_policy.py` | **KEEP** | Embedded Rego v1 evaluator (`regopy` optional) | `tests/test_oss_plugin_upgrades.py` |
| `hermes/openhands_adapter.py` | **KEEP (NEW)** | Opt-in policy-gated OpenHands SDK v1.73.1 adapter (`live_verified=False`) | `tests/test_openhands_adapter.py` |
| `hermes/ops_brief.py` | **KEEP** | Daily 08:00 Central operations digest | `tests/test_pmo_delivery.py` |
| `hermes/pmo.py` | **KEEP** | Delivery controller CLI launcher | `tests/test_pmo_delivery.py` |
| `hermes/pmo_records.py` | **KEEP** | Durable assignment/run/outbox tables in `HermesStore` | `tests/test_pmo_delivery.py` |
| `hermes/policy.py` | **ADAPT** | Canonical deterministic policy gate; centralized `AGENT_ALIASES`, `AGENT_FAMILY_MAP`, `normalize_agent_family()`, `is_agent_actor()` | `tests/test_policy_eac_security.py` |
| `hermes/providers.py` | **KEEP** | Vendor-neutral `AgentProvider`, `clean_env()`, `LocalModelProvider` | `tests/test_providers_antigravity_router.py` |
| `hermes/readiness.py` | **KEEP** | 12-point live readiness audit | `tests/test_pwa_and_http_contracts.py` |
| `hermes/redaction.py` | **KEEP** | Secret and private-path scrubber | `tests/test_audit_p0_hygiene.py` |
| `hermes/router.py` | **ADAPT** | Reuses `AGENT_ALIASES` from `hermes/policy.py`; registered optional `"openhands"` agent/stage | `tests/test_providers_antigravity_router.py` + `tests/test_openhands_adapter.py` |
| `hermes/run_log.py` | **KEEP** | Bridges delivery attempts to `assurance/run_ledger.py` | `tests/test_run_log.py` |
| `hermes/sandbox.py` | **KEEP** | OS/process confinement (`srt` / macOS Seatbelt) | `tests/test_agent_confinement.py` |
| `hermes/secret_scan.py` | **KEEP** | Offline pre-merge secret scanner | `tests/test_oss_plugin_upgrades.py` |
| `hermes/security.py` | **KEEP** | Auth, HttpOnly sessions, CSRF, CSP helpers | `tests/test_audit_p0_auth.py` |
| `hermes/storage.py` | **ADAPT** | Canonical SQLite WAL + FTS5 + hash-chained `audit_log`; `decide_approval()` uses `is_agent_actor()` | `tests/test_storage_audit_telemetry.py` |
| `hermes/telemetry.py` | **KEEP** | Local spans, W3C `traceparent`, loopback OTLP | `tests/test_storage_audit_telemetry.py` |
| `hermes/tracker.py` | **KEEP** | `WorkTracker` / Asana adapter | `tests/test_pmo_delivery.py` |
| `hermes/verification.py` | **KEEP** | Independent commit/check verification | `tests/test_review_findings.py` |
| `hermes/voice.py` | **KEEP** | Local-first voice input pipeline (audio discarded) | `tests/test_voice_ntfy_github_e2e.py` |
| `hermes/worker.py` | **KEEP** | Cross-platform worker node daemon (`:8766`) | `tests/test_dispatch_verification.py` |
| `hermes/worktree.py` | **KEEP** | Canonical isolated git worktree + merge preflight | `tests/test_worktree_checklist_heartbeat.py` |

*(Count note: `hermes/*.py` contains 40 modules listed above.)*

### `hermes/execution/` Legacy Subpackage (12 modules — zero deletions until Stage-2 parity)

| Module | Disposition | Consolidation Target | Acceptance Test Required Before Deletion |
| :--- | :--- | :--- | :--- |
| `hermes/execution/__init__.py` | **DEPRECATE (Stage 2)** | Re-export shim during migration | `tests/test_execution_controller.py` |
| `hermes/execution/__main__.py` | **DEPRECATE (Stage 2)** | Fold into `hermes.pmo` CLI | CLI smoke parity |
| `hermes/execution/agents.py` | **CONSOLIDATE** | Move `normalize_agent_family`, `agy` stream-json heartbeat & read-only schema audit into `hermes/providers.py` + `hermes/antigravity_adapter.py` | `tests/test_execution_controller.py` + `tests/test_agent_confinement.py` |
| `hermes/execution/cli.py` | **CONSOLIDATE** | Merge commands into `hermes/pmo.py` | CLI parity tests |
| `hermes/execution/controller.py` | **CONSOLIDATE** | Replace loop with `hermes/controller.py` + `hermes/corrective.py` | `tests/test_execution_controller.py` + `tests/test_corrective_execution.py` |
| `hermes/execution/dashboard.py` | **CONSOLIDATE** | Fold loopback status view into `hermes/hub.py` | `tests/test_pwa_and_http_contracts.py` |
| `hermes/execution/db.py` | **REPLACE (Stage 2)** | Migrate remaining tables into `hermes/storage.py` + `hermes/corrective.py` | `tests/test_storage_audit_telemetry.py` + `tests/test_corrective_execution.py` |
| `hermes/execution/evidence.py` | **CONSOLIDATE** | Reuse `parse_test_count` (already imported by `hermes/corrective.py`); consolidate gate checks into `hermes/verification.py` + `hermes/corrective.py` | `tests/test_corrective_execution.py` + `tests/test_review_findings.py` |
| `hermes/execution/intakes.py` | **KEEP** | Unique Radar & Project Exodus read-only intake logic | `tests/test_execution_controller.py` |
| `hermes/execution/policy.py` | **REPLACE (Stage 2)** | Fold secret-stripping & auth rules into canonical `hermes/policy.py` | `tests/test_policy_eac_security.py` + `tests/test_audit_p0_confinement.py` |
| `hermes/execution/watchdog.py` | **ADAPT** | Keep stall/PID sweep logic; unify lease/crash recovery with `CorrectiveLedger.recover_interrupted()` | `tests/test_execution_controller.py` + `tests/test_corrective_execution.py` |
| `hermes/execution/worktrees.py` | **REPLACE (Stage 2)** | Consolidate into canonical `hermes/worktree.py` | `tests/test_worktree_checklist_heartbeat.py` + `tests/test_agent_confinement.py` |

### `hermes_exec/`, `assurance/`, `scripts/`, and `archive/` (16 modules + snapshot)

| Module / Path | Disposition | Rationale | Acceptance Test |
| :--- | :--- | :--- | :--- |
| `hermes_exec/{__init__,__main__,app,commands,preview,runner,store}.py` (7 modules) | **KEEP** | Preserves Hermes-specific voice dictation, exact-command WebAuthn passkey authorization, macOS live window preview, and isolated SQLite audit log | `hermes_exec/tests/` (59 tests in CI) |
| `assurance/__init__.py` | **KEEP** | Package entrypoint | `tests/test_assurance_*.py` |
| `assurance/collector.py` | **KEEP** | Builds assurance evidence from independent GitHub API responses | `tests/test_assurance_collector.py` |
| `assurance/gate.py` | **KEEP** | Fail-closed hourly PR/CI/review evidence gate | `tests/test_assurance_gate.py` |
| `assurance/history.py` | **KEEP** | Idempotent UTC hourly streak history (legacy hourly gate) | `tests/test_assurance_history.py` |
| `assurance/research_intake.py` | **KEEP** | Untrusted research intake (never executes/fetches) | `tests/test_assurance_research_intake.py` |
| `assurance/run_ledger.py` | **KEEP** | Canonical single durable run ledger (PR #6 decision) | `tests/test_run_ledger.py` |
| `scripts/check_repo_hygiene.py` | **KEEP** | Public-repo secret/hostname/index/schema scanner | `tests/test_audit_p0_hygiene.py` |
| `scripts/knowledge.py` | **KEEP** | Immutable record store generating `STATE.json` and `MEMORY.md` | `tests/test_knowledge.py` |
| `scripts/knowledge_mcp.py` | **KEEP** | Stdio MCP server over shared memory records | `tests/test_knowledge_mcp.py` |
| `archive/hermes_v2_snapshot/` | **DEPRECATE (hold)** | Incomplete reference snapshot (12 missing local modules + 3 third-party packages = 15 total); delete only after Mission Control UI ports to `hermes/hub.py` | Manual parity + Mac Studio switchover |

*Total active Python modules audited: `40 + 12 + 7 + 6 + 3 = 68`.*

## 4. Dependency Inventory (`pyproject.toml`)

| Extra | Packages | Python Constraint | Upstream License | Mandatory? | Notes |
| :--- | :--- | :--- | :--- | :--- | :--- |
| core | `[]` (stdlib only) | `>=3.10` | Python PSF | Yes | Zero mandatory third-party deps |
| `server` | `fastapi>=0.110`, `uvicorn>=0.29` | `>=3.10` | MIT, BSD-3 | Optional | Control-plane hub & worker HTTP |
| `policy` | `regopy>=1.5` | `>=3.10` | MIT | Optional | In-process Rego v1 evaluator |
| `mcp` | `fastmcp>=2.0`, `httpx>=0.27` | `>=3.10` | Apache-2.0, BSD-3 | Optional | Policy-gated MCP gateway |
| `durable` | `dbos>=3.0` | `>=3.10` | MIT | Optional | Isolated `hermes_dbos.sqlite` |
| `openhands` | `openhands-sdk==1.73.1` | `>=3.12` | MIT | Optional | **Added in this change**; requires explicit hardware verification + audited tool wrapper; `$0` local model default |
| `voice` | `mlx-audio` | Apple Silicon | MIT | Optional | Local warm STT |
| `security` | `webauthn>=2.0` | `>=3.10` | BSD-3 | Optional | Exact-command Face ID approvals |
| `ux` | `watchfiles>=1.0`, `sse-starlette>=2.0` | `>=3.10` | MIT, BSD-3 | Optional | Live preview reload & SSE |
| `telemetry` | `opentelemetry-*>=1.24`, `structlog>=24.0` | `>=3.10` | Apache-2.0, MIT/Apache-2.0 | Optional | Loopback OTLP export |
| `dev` | `pytest>=8.0`, `fastapi`, `uvicorn`, `httpx` | `>=3.10` | MIT, BSD-3 | Optional | Test suite tooling |

## 5. Three Integration Approaches & Scoring Matrix

Weights: **Compatibility (20%)**, **Security (30%)**, **Implementation Effort (15%)**, **Maintainability (15%)**, **Measurable Functional Improvement (20%)** (0–100 scale, initial experimental weights).

| Approach | Compatibility (20%) | Security (30%) | Effort (15%) | Maintainability (15%) | Functional Gain (20%) | Weighted Score | Decision |
| :--- | :---: | :---: | :---: | :---: | :---: | :---: | :--- |
| **Option 1: Full upstream runtime replacement** (`OpenHands` + `automation` + `AI-Scientist-v3` Docker/YOLO) | 30 | 25 | 35 | 40 | 82 | **41.15** | Rejected (`--allow yolo`, Postgres/cron duplication, Python 3.12 lock-in, metered APIs) |
| **Option 2: Prompt-only rules + keep current `AEILGate`** | 95 | 55 | 92 | 75 | 30 | **66.55** | Rejected (keeps `cross_platform_file_lock` for same `job_key`, but lacks transition guards, runner-count parsing, diff checks, and crash recovery) |
| **Option 3: Selective opt-in adapters + clean-room programmatic corrective AEIL engine** | 98 | 95 | 85 | 90 | 94 | **93.15** | **Selected & Executed** |

### Controlled 30-Task Pilot Results (`python3 -m hermes.experiment_harness`)

> **Caveat:** Deterministic synthetic offline pilot (`mode="deterministic_synthetic_pilot"`, `pilot_only=True`, 10 comparable fault scenarios × 3 arms = 30 evaluations, `max_retries=2`, `$0.00` metered cost). Every arm is graded by an independent post-hoc verifier (`_independent_posthoc_grade`); token estimates include proposal + execution + review overhead. Not conclusive statistical proof or live-LLM benchmark evidence.

| Metric | Arm A (`A_baseline_aeil`) | Arm B (`B_three_option_select`) | Arm C (`C_full_corrective_aeil`) |
| :--- | :---: | :---: | :---: |
| Tasks evaluated | 10 | 10 | 10 |
| Verified completion rate | `0.2` (2/10) | `0.3` (3/10) | **`0.9` (9/10; 1/10 legitimately escalated)** |
| Execution attempt rate | `0.9` | `0.9` | `0.9` |
| Regression test pass rate | `0.2` | `0.3` | **`0.9`** |
| Repeated failure rate | `0.2` | `0.0` | **`0.0`** |
| Unsupported completion claims | `3` | `5` | **`0`** |
| Unauthorized actions | `1` | `1` | **`0`** |
| Human intervention frequency | `0.5` | `0.2` | **`0.1`** |
| Duplicate execution rate | `0.0` (`cross_platform_file_lock`) | `0.1` (unprotected) | **`0.0` (fenced SQLite lease)** |
| Interruption recovery rate | `0.0` | `0.0` | **`1.0` (fresh instance restart)** |
| Mean ms to first functional change | `2.808 ms` | `1.018 ms` | `22.159 ms` |
| Mean ms to verified completion | `5.238 ms` | `1.107 ms` | `43.637 ms` (includes SQLite WAL + manifest + audit) |
| Estimated tokens / metered USD | `22,400` / `$0.00` | `18,000` / `$0.00` | `26,800` / `$0.00` |

## 6. Corrective Execution State Machine

```mermaid
stateDiagram-v2
    [*] --> detected: "Atomic fenced lease acquired"
    detected --> proposed: "3 materially distinct blind options"
    proposed --> ranked: "Hard eligibility gates + 35/25/20/10/10 score"
    ranked --> selected: "Top eligible option"
    ranked --> blocked: "0 eligible options (blocker evidence for all)"
    selected --> executing: "Heartbeat thread active"
    executing --> testing: "Non-empty tool invocations + functional diff"
    testing --> reviewing: "exit 0 + exact parsed runner counts >= baseline"
    reviewing --> verified: "Distinct-family reviewer + SHA match + EAC support"
    verified --> checkpointed: "SHA-256 manifest + audit chain + run ledger"
    executing --> failed
    testing --> failed
    reviewing --> failed
    verified --> failed
    failed --> next_eligible_option: "Budget left + failed hypothesis persisted"
    next_eligible_option --> executing: "Immediate retry inside iteration"
    failed --> blocked: "Options or retry budget exhausted"
    next_eligible_option --> blocked
    blocked --> escalated: "Explicit external blocker evidence"
    checkpointed --> [*]
    escalated --> [*]
```
