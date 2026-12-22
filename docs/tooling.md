# Open-Source Shortlist & Integration Status

[Back to the overview](../README.md)

Each tool is evaluated against a concrete acceptance check before earning adoption in the live Mac Studio deployment.

| Priority | Tool | What it adds | Current Status | What earns live adoption |
| --- | --- | --- | --- | --- |
| 1. First plugin | [GitHub MCP Server](https://github.com/github/github-mcp-server) / Read-Only API | Read-only PR and check status from allowlisted repos. | **Read-only client implemented & tested** (`hermes/github_readonly.py`, `GET /github/pr-status`); live MCP/token wiring pending hardware setup. | Report failed checks with source links; enforce read-only token and repo allowlist. |
| 2. Reliability spike | [DBOS Python](https://docs.dbos.dev/python/programming-guide) | Durable queues and checkpointed workflows vs. SQLite WAL baseline. | **SQLite WAL baseline implemented & drill-tested** (`hermes/storage.py`, `tests/test_failure_drills.py`); DBOS comparison optional later. | Prove interrupt/restart recovery improves meaningfully over the SQLite WAL + idempotency baseline. |
| 3. Observability | [OpenTelemetry Python](https://opentelemetry.io/docs/languages/python/) | Trace across request, approval, queue, execution, and failover. | **Local tracer + optional OTel bridge implemented & tested** (`hermes/telemetry.py`, `GET /traces`). | Explain latency/failovers from local traces without exporting raw prompts or secrets. |
| 4. Shared policy | [Open Policy Agent](https://www.openpolicyagent.org/docs) | Shared testable allow/deny/review policy across hub and workers. | **Shared Python `PolicyEngine` + `external_evaluator` hook implemented** (`hermes/policy.py`, fail-closed on OPA errors). | Run identical Rego/JSON policy bundles at hub and workers once rule count outgrows Python allowlists. |
| 5. Voice follow-up | [whisper.cpp](https://github.com/ggml-org/whisper.cpp) | Local STT alternative to `mlx-whisper`. | **Both backends + WER/latency benchmark harness implemented** (`hermes/voice.py`). | Benchmark on physical Apple Silicon hardware and keep one engine. |

**First useful slice (implemented at `GET /github/pr-status`):** ask from a phone, “What failed on this PR?” Get the precise failing check(s), direct URLs, commit SHA, and a traceable read-only result.
