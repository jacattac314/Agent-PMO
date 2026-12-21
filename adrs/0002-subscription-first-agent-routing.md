# 0002: Subscription-First Agent Routing

- **Status:** Accepted
- **Date:** 2026-12-21
- **Tracks:** `hermes` | `tri-chat`

## Context

Hermes coordinates several coding agents (Claude, Codex, Gemini, Grok, Muse) plus local models. The operator already pays for consumer subscriptions to these tools. Calling the providers' metered APIs instead would add a second, unbounded bill, and a stray API key in the environment can silently switch a CLI from subscription to metered billing.

## Decision

- Run every hosted agent through its **official CLI**, signed in to the operator's subscription.
- Before launching a CLI, `clean_env()` strips `ANTHROPIC_API_KEY`, `OPENAI_API_KEY`, `GEMINI_API_KEY`, `GOOGLE_API_KEY` and `CLAUDE_API_KEY` from its environment.
- Treat plan limits as a routing signal: when output matches `LIMIT_MARKERS`, mark the agent exhausted and fail over to the next eligible agent in a fixed priority order.
- Local models (Ollama, LM Studio) are the zero-cost route for private or routine work.

## Alternatives Considered

- **Metered APIs everywhere:** simplest to integrate and easiest to parallelize, but costs scale with usage and need separate budgeting.
- **A single provider:** simpler, but one plan limit stops all work and removes model diversity.

## Consequences

- **Positive:** Predictable cost; no accidental API billing; work keeps flowing when one plan runs out.
- **Negative / Trade-offs:** Bound by CLI behavior and plan limits; exhaustion is tracked per process and resets on restart; parallelism is capped by subscriptions rather than by money.
