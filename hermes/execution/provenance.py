"""Controller-owned dispatch context; a configuration fingerprint, not model attestation."""
from __future__ import annotations

import hashlib
import json
import re
from typing import Any


def _digest(value: str) -> str:
    return hashlib.sha256(value.encode("utf-8")).hexdigest()


def dispatch_context(*, agent: str, strategy: str, effort: str, timeout: int,
                     reviewer: str, automatic_auditor: bool, shared_server: bool,
                     injected_executor: bool, resumed: bool, base_commit: str,
                     prompt: str, test_command: str) -> dict[str, Any]:
    """Describe what the controller requested without persisting prompt or command text.

    Provider-selected model/version and backend behavior are explicitly unknown.
    This fingerprint groups identical declared settings, not identical model weights.
    """
    settings = {
        "schema_version": 1,
        "agent": agent,
        "strategy": strategy,
        "effort": effort,
        "timeout_seconds": timeout,
        "requested_reviewer": reviewer,
        "automatic_auditor": automatic_auditor,
        "shared_server": shared_server,
        "executor": "injected" if injected_executor else "provider",
        "model_version": None,
    }
    return {
        "configuration": settings,
        "configuration_sha256": _digest(json.dumps(settings, sort_keys=True, separators=(",", ":"))),
        "input": {
            "base_commit": base_commit,
            "prompt_sha256": _digest(prompt),
            "test_command_sha256": _digest(test_command),
            "resumed": resumed,
        },
    }

def validate_dispatch_context(context: dict[str, Any], *, agent: str, strategy: str,
                              reviewer: str, base_commit: str, test_command: str) -> None:
    """Reject unexpected fields, malformed digests and mismatched run metadata."""
    if not isinstance(context, dict) or set(context) != {"configuration", "configuration_sha256", "input"}:
        raise ValueError("Invalid dispatch context fields")
    settings, inputs = context["configuration"], context["input"]
    if not isinstance(settings, dict) or set(settings) != {
        "schema_version", "agent", "strategy", "effort", "timeout_seconds", "requested_reviewer",
        "automatic_auditor", "shared_server", "executor", "model_version",
    } or not isinstance(inputs, dict) or set(inputs) != {
        "base_commit", "prompt_sha256", "test_command_sha256", "resumed",
    }:
        raise ValueError("Invalid dispatch context shape")
    if (
        type(settings["schema_version"]) is not int or settings["schema_version"] != 1
        or settings["agent"] != agent or settings["strategy"] != strategy
        or settings["requested_reviewer"] != reviewer
        or settings["effort"] not in ("medium", "high")
        or type(settings["timeout_seconds"]) is not int or settings["timeout_seconds"] < 1
        or settings["executor"] not in ("injected", "provider")
        or settings["model_version"] is not None
        or any(type(settings[key]) is not bool for key in ("automatic_auditor", "shared_server"))
        or type(inputs["resumed"]) is not bool
        or inputs["base_commit"] != base_commit
        or inputs["test_command_sha256"] != _digest(test_command)
        or not isinstance(base_commit, str) or not re.fullmatch(r"[0-9a-f]{40}|[0-9a-f]{64}", base_commit)
        or any(not isinstance(inputs[key], str) or not re.fullmatch(r"[0-9a-f]{64}", inputs[key])
               for key in ("prompt_sha256", "test_command_sha256"))
        or any(not isinstance(settings[key], str) or not re.fullmatch(r"[A-Za-z0-9_.-]{1,80}", settings[key])
               for key in ("agent", "strategy"))
        or not isinstance(settings["requested_reviewer"], str)
        or not re.fullmatch(r"[A-Za-z0-9_.-]{0,80}", settings["requested_reviewer"])
        or context["configuration_sha256"] != _digest(json.dumps(settings, sort_keys=True, separators=(",", ":")))
    ):
        raise ValueError("Invalid or mismatched dispatch provenance")
