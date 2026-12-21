# Open-source shortlist

[Back to the overview](../README.md)

These are candidates, not installed integrations. Keep the first implementation to one project and one authorized device. Add one tool at a time and keep it only if it passes the check below.

| Priority | Tool | What it adds | What earns adoption |
| --- | --- | --- | --- |
| 1. First plugin | [GitHub MCP Server](https://github.com/github/github-mcp-server) | Read-only PR and check status from one authorized repo. | Report the failed check with a source link; no repository writes available. Restrict the actual credential as well as the exposed tools. |
| 2. First reliability spike | [DBOS Python](https://docs.dbos.dev/python/programming-guide) | Durable queues and checkpointed workflows; compare against the simple SQLite baseline. | Interrupt and restart a job: it resumes or stops explicitly, without replaying a non-idempotent action or using an expired approval. Evaluate Postgres separately if the deployment needs it. |
| 3. After the first end-to-end run | [OpenTelemetry Python](https://opentelemetry.io/docs/languages/python/) | A trace across request, approval, queue, execution, and result. | Explain where time went using a local trace, without exporting raw prompts or output. Trace telemetry is not the approval audit log. |
| 4. Once policy is shared across components | [Open Policy Agent](https://www.openpolicyagent.org/docs) | Testable allow, deny, and review decisions outside the model. | Run the same policy cases at the hub and worker. The app still verifies operator identity, records approval, and enforces the decision. |
| 5. Voice follow-up | [whisper.cpp](https://github.com/ggml-org/whisper.cpp) | Local speech-to-text alternative to the proposed MLX Whisper path. | Compare push-to-talk transcription accuracy and latency on Apple Silicon. Keep one engine; speech-to-text does not add calling or phone numbers. |

**First useful slice:** ask from a phone, “What failed on this PR?” Get the precise check, a direct link, and a traceable result. Keep it read-only before adding local execution or more devices.
