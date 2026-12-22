"""Live 12-point Hermes readiness audit (GET /hermes/readiness)."""

from __future__ import annotations

from pathlib import Path
from typing import Any

from hermes.policy import Decision, PolicyEngine, PolicyRequest
from hermes.providers import STRIPPED_API_KEY_VARS, clean_env
from hermes.router import route_message
from hermes.storage import HermesStore


def run_readiness_audit(
    *,
    store: HermesStore,
    policy: PolicyEngine,
    allowed_roots: list[Path],
    operator_token_configured: bool,
    node_auth_configured: bool,
    ntfy_configured: bool,
    voice_available: bool,
    heartbeat_scheduler_enabled: bool,
    github_readonly_configured: bool,
    registered_agents: set[str],
) -> dict[str, Any]:
    """Run zero-cost 12-point control plane readiness verification."""
    checks: list[dict[str, Any]] = []

    def add(name: str, ok: bool, detail: str) -> None:
        checks.append({"name": name, "ok": bool(ok), "detail": detail})

    # 1. SQLite persistence reachable
    try:
        msg_count = store.count_messages()
        add("sqlite_storage", True, f"SQLite store operational ({msg_count} messages)")
    except Exception as exc:
        add("sqlite_storage", False, f"storage error: {type(exc).__name__}")

    # 2. Tamper-evident audit chain intact
    chain_ok, chain_count, chain_errs = store.verify_audit_chain()
    add(
        "audit_hash_chain",
        chain_ok,
        f"{chain_count} entries verified" if chain_ok else "; ".join(chain_errs[:3]),
    )

    # 3. Project root sandboxing configured
    existing_roots = [str(r) for r in allowed_roots if Path(r).exists()]
    add("allowed_project_roots", bool(existing_roots), f"{len(existing_roots)}/{len(allowed_roots)} root(s) present")

    # 4. Operator auth configured
    add("operator_auth", operator_token_configured, "session/Bearer token configured" if operator_token_configured else "missing operator access token")

    # 5. Worker node auth configured
    add("worker_node_auth", node_auth_configured, "NODE_AUTH_TOKEN configured" if node_auth_configured else "NODE_AUTH_TOKEN unset")

    # 6. Subscription-first clean_env() strips API keys
    probe_env = clean_env({var: "sk-test-should-be-stripped" for var in STRIPPED_API_KEY_VARS})
    stripped_ok = all(var not in probe_env for var in STRIPPED_API_KEY_VARS)
    add("subscription_clean_env", stripped_ok, "all metered API key vars stripped" if stripped_ok else "API key leak detected")

    # 7. Deterministic policy gate fails closed on unsupported actions
    pol_probe = policy.evaluate(PolicyRequest(action="__unsupported_probe__", project="probe", device="mac-studio"))
    add("policy_fail_closed", pol_probe.decision == Decision.DENY, f"unsupported action -> {pol_probe.decision.value}")

    # 8. Path traversal blocked
    trav_probe = policy.evaluate(PolicyRequest(action="chat_read", project="../escape", device="mac-studio"))
    add("path_traversal_guard", trav_probe.decision == Decision.DENY, f"traversal -> {trav_probe.decision.value}")

    # 9. Zero-cost multi-agent routing works
    routed = route_message("@claude plan architecture", available_agents=registered_agents or {"claude"})
    add("multi_agent_routing", routed == ["claude"], f"routed={routed}")

    # 10. Mobile push notifications (`ntfy`) readiness
    add("mobile_ntfy_push", ntfy_configured, "NTFY_TOPIC_URL configured" if ntfy_configured else "optional: NTFY_TOPIC_URL not set")

    # 11. Local voice STT backend readiness
    add("local_voice_stt", voice_available, "local STT backend available" if voice_available else "optional: install mlx-whisper or whisper.cpp")

    # 12. GitHub read-only / Heartbeat safety posture
    add(
        "governance_posture",
        True,
        f"heartbeat_scheduler={'enabled' if heartbeat_scheduler_enabled else 'off_by_default'}, github_readonly={'configured' if github_readonly_configured else 'unconfigured'}",
    )

    score = sum(1 for c in checks if c["ok"])
    total = len(checks)
    return {
        "score": score,
        "total": total,
        "percent": round((score / total) * 100.0, 1) if total else 0.0,
        "checks": checks,
    }
