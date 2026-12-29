"""Embedded Open Policy Agent (OPA / Rego v1) evaluator for PolicyEngine (ADR 0004).

Plugs directly into `PolicyEngine(external_evaluator=RegoPolicyEvaluator(...))` so
the hub and every worker evaluate the exact same tested Rego bundle outside the LLM:
- Prefers in-process Microsoft `regopy` (`microsoft/rego-cpp`) wheels (zero sidecar daemon).
- Optionally falls back to the `opa eval` CLI binary if `regopy` is not installed.
- Strictly fail-closed: any Rego parse/eval error or unknown result returns `Decision.DENY`.
"""

from __future__ import annotations

import json
import shutil
import subprocess
from pathlib import Path
from typing import Any

from hermes.policy.engine import Decision, PolicyRequest

try:
    import regopy as _regopy  # type: ignore[import-not-found]
except Exception:  # pragma: no cover - optional dependency
    _regopy = None

DEFAULT_POLICY_PATH = Path(__file__).resolve().parent.parent / "config" / "policy" / "hermes.rego"

_DECISION_MAP: dict[str, Decision] = {
    "allow": Decision.ALLOW,
    "require_approval": Decision.REQUIRE_APPROVAL,
    "deny": Decision.DENY,
}


def policy_request_to_input(req: PolicyRequest) -> dict[str, Any]:
    """Serialize a PolicyRequest to deterministic OPA input JSON."""
    return {
        "action": req.action,
        "project": req.project,
        "device": req.device,
        "project_path": req.project_path or "",
        "actor": req.actor,
        "metadata": dict(req.metadata or {}),
    }


def _parse_decision_value(value: Any) -> Decision:
    """Map a Rego evaluation result to a fail-closed Decision."""
    if isinstance(value, dict):
        raw = str(value.get("decision", "")).strip().lower()
    else:
        raw = str(value or "").strip().lower()
    return _DECISION_MAP.get(raw, Decision.DENY)


class RegoPolicyEvaluator:
    """Callable external policy evaluator backed by Rego v1 (`regopy` or `opa` CLI)."""

    def __init__(
        self,
        policy_path: Path | str = DEFAULT_POLICY_PATH,
        *,
        query: str = "data.hermes.policy.result",
        prefer_backend: str = "auto",
        regopy_module: Any = None,
        which_fn: Any = None,
    ) -> None:
        self.policy_path = Path(policy_path)
        self.query = query
        self.prefer_backend = (prefer_backend or "auto").strip().lower()
        self._regopy = regopy_module if regopy_module is not None else _regopy
        self._which = which_fn or shutil.which

    def available_backend(self) -> str:
        if self.prefer_backend in ("auto", "regopy") and self._regopy is not None:
            return "regopy"
        if self.prefer_backend in ("auto", "opa") and self._which("opa"):
            return "opa"
        return "none"

    def _eval_regopy(self, inp: dict[str, Any]) -> dict[str, Any]:
        policy_text = self.policy_path.read_text(encoding="utf-8")
        interp = self._regopy.Interpreter()
        interp.add_module(str(self.policy_path.name), policy_text)
        interp.set_input(inp)
        output = interp.query(self.query)
        if hasattr(output, "expressions"):
            exprs = output.expressions()
            if not exprs:
                return {"decision": "deny", "reason": "empty regopy result"}
            first = exprs[0]
            if hasattr(first, "json") and callable(first.json):
                val = json.loads(first.json())
            else:
                val = first.value
        else:
            val = output
        if isinstance(val, dict):
            return val
        return {"decision": str(val or "deny")}

    def _eval_opa_cli(self, inp: dict[str, Any]) -> dict[str, Any]:
        opa_bin = self._which("opa")
        if not opa_bin:
            return {"decision": "deny", "reason": "opa binary unavailable"}
        proc = subprocess.run(
            [str(opa_bin), "eval", "--stdin-input", "--data", str(self.policy_path), "--format", "json", self.query],
            input=json.dumps(inp),
            capture_output=True,
            text=True,
            timeout=10,
            shell=False,
        )
        if proc.returncode != 0:
            return {"decision": "deny", "reason": "opa eval failed"}
        parsed = json.loads(proc.stdout or "{}")
        exprs = (parsed.get("result") or [{}])[0].get("expressions") or []
        if not exprs:
            return {"decision": "deny", "reason": "empty opa result"}
        val = exprs[0].get("value")
        return val if isinstance(val, dict) else {"decision": str(val or "deny")}

    def evaluate_raw(self, req: PolicyRequest) -> dict[str, Any]:
        """Evaluate Rego policy and return structured result dict (fail-closed on any error)."""
        if not self.policy_path.is_file():
            return {"decision": "deny", "rule_id": "opa_missing_policy", "reason": "Rego policy file not found"}
        inp = policy_request_to_input(req)
        backend = self.available_backend()
        try:
            if backend == "regopy":
                res = self._eval_regopy(inp)
            elif backend == "opa":
                res = self._eval_opa_cli(inp)
            else:
                return {"decision": "deny", "rule_id": "opa_backend_unavailable", "reason": "No Rego backend (regopy/opa) installed"}
            decision = _parse_decision_value(res)
            return {
                "decision": decision.value,
                "rule_id": str(res.get("rule_id", "rego_policy")),
                "reason": str(res.get("reason", "")),
                "backend": backend,
            }
        except Exception as exc:
            # ADR 0004: Policy evaluation errors always fail closed.
            return {"decision": "deny", "rule_id": "opa_eval_error", "reason": f"Rego error: {type(exc).__name__}"}

    def __call__(self, req: PolicyRequest) -> Decision:
        """Callable matching `PolicyEngine.external_evaluator`."""
        raw = self.evaluate_raw(req)
        return _parse_decision_value(raw)
