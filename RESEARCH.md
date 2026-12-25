# Sourced Research Findings (`RESEARCH.md`)

Consolidated research shortlist and architecture references with explicit verification status. Untrusted URLs are never fetched or executed automatically; intake validation rules are implemented in [`assurance/research_intake.py`](assurance/research_intake.py).

## Infrastructure & Tooling Research

| ID | Topic | Source URL | Finding / Pattern | Contributing Agent | Timestamp | Verification Status | Notes |
| --- | --- | --- | --- | --- | --- | --- | --- |
| `R-0001` | Read-only GitHub MCP | <https://github.com/github/github-mcp-server> | Read-only PR and check status lookup from one allowlisted repository without write tokens. | repo baseline / gemini | 2026-12-25T20:55:00Z | proposed | Listed as Priority 1 plugin in [`docs/tooling.md`](docs/tooling.md); live integration unverified on PR #3. |
| `R-0002` | Durable Checkpointed Workflows | <https://docs.dbos.dev/python/programming-guide> | SQLite-compatible durable queues and checkpointed recovery; compare against plain SQLite baseline. | repo baseline / gemini | 2026-12-25T20:55:00Z | proposed | Prototyped in sibling PR #7 (`hermes/durable.py`); not merged to `main`. |
| `R-0003` | Local Tracing | <https://opentelemetry.io/docs/languages/python/> | End-to-end request/approval/queue/execution timing traces without exporting raw prompts. | repo baseline / gemini | 2026-12-25T20:55:00Z | proposed | Telemetry is separate from the approval audit log ([`docs/tooling.md`](docs/tooling.md)). |
| `R-0004` | Shared Policy Engine | <https://www.openpolicyagent.org/docs> | Externalized Rego allow/deny/review policy evaluable identically across hub and worker. | repo baseline / gemini | 2026-12-25T20:55:00Z | proposed | Prototyped in sibling PR #7 (`config/policy/hermes.rego`, `hermes/opa_policy.py`); not merged to `main`. |
| `R-0005` | Local Speech-to-Text | <https://github.com/ggml-org/whisper.cpp> | Local push-to-talk transcription alternative to `mlx-whisper` on Apple Silicon. | repo baseline / gemini | 2026-12-25T20:55:00Z | proposed | Benchmark against `mlx-whisper` still pending ([`docs/voice-cli.md`](docs/voice-cli.md)). |
| `R-0006` | Durable Execution Pattern | <https://docs.temporal.io/> | Reference pattern for idempotent retries and crash recovery (pattern reference, not an added dependency). | PR #3 baseline | 2026-12-22T10:00:00Z | reference_only | Cited in [`docs/architecture/WORKFORCE-AND-EXECUTION-ROADMAP.md`](docs/architecture/WORKFORCE-AND-EXECUTION-ROADMAP.md). |
| `R-0007` | Persistent Graph Checkpoints | <https://docs.langchain.com/oss/python/langgraph/overview> | Reference pattern for resumable state checkpoints across multi-step agent runs. | PR #3 baseline | 2026-12-22T10:00:00Z | reference_only | Implemented locally with stdlib SQLite in `assurance/knowledge_store.py` (`checkpoints` table). |
| `R-0008` | Multi-Agent Adversarial Review | <https://github.com/microsoft/autogen> | Pattern reference for independent review and adversarial challenge workflows. | PR #3 baseline | 2026-12-22T10:00:00Z | reference_only | Implemented locally with deterministic evidence scoring in `assurance/knowledge_store.py`. |
| `R-0009` | Antigravity Headless CLI | <https://antigravity.google/docs/cli/headless/> | Candidate optional execution provider behind Hermes vendor-neutral adapter. | PR #3 baseline | 2026-12-22T10:00:00Z | unverified | Live CLI/SDK contract, auth, quotas, and sandbox gates not yet executed ([`docs/architecture/HERMES-SYSTEM.md`](docs/architecture/HERMES-SYSTEM.md)). |
| `R-0010` | Model Context Protocol (MCP) | <https://modelcontextprotocol.io/> | Vendor-neutral JSON-RPC 2.0 tool interface allowing Claude, Gemini, and ChatGPT/Codex to query one shared knowledge store. | gemini | 2026-12-25T21:10:00Z | locally_tested | Implemented in stdlib Python (`assurance/knowledge_mcp.py`, protocol `2024-11-05`) and tested over stdio. |

## Open Research Questions

1. **Embedding/Vector Upgrade Path:** Evaluate whether SQLite FTS5 + lexical/trigram cosine similarity (`assurance/knowledge_store.py`) is sufficient for cross-session retrieval, or whether local Ollama embeddings / local Qdrant should be added as an optional, strictly local plugin later.
2. **Unified MCP Deployment:** Verify live MCP stdio registration in Claude Code, Gemini/Antigravity, and Codex/ChatGPT CLI against a single shared local SQLite file under concurrent reads/writes.
3. **Cross-PR Convergence Plan:** Reconcile open PRs `#1`–`#10` and `claude/one-hermes` into a minimal merge sequence without losing verified assurance tests or violating public-repo hygiene.
