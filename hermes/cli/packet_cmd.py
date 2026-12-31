"""`hermes packet` — build a bounded context packet for a fresh agent window."""
from __future__ import annotations

import json
from pathlib import Path

from hermes.kernel.config import load_repo_config
from hermes.kernel.packet import DEFAULT_MAX_PACKET_BYTES, build_task_packet


def run_packet_command(
    *,
    goal: str,
    repo: str,
    checks: list[str] | None = None,
    layer: str = "",
    allowed_paths: list[str] | None = None,
    base_ref: str | None = None,
    failure_log: str | None = None,
    max_bytes: int = DEFAULT_MAX_PACKET_BYTES,
    as_json: bool = False,
) -> int:
    try:
        cfg = load_repo_config(repo)
    except ValueError as exc:
        msg = str(exc)
        print(json.dumps({"error": msg}, indent=2) if as_json else f"Error: {msg}")
        return 1

    eff_checks = list(checks) if checks else list(cfg.checks)
    eff_base = base_ref if base_ref is not None else (cfg.base or "HEAD")

    failure_output = ""
    if failure_log:
        log_path = Path(failure_log).expanduser().resolve()
        if not log_path.is_file():
            msg = f"failure log file does not exist: {log_path}"
            print(json.dumps({"error": msg}, indent=2) if as_json else f"Error: {msg}")
            return 1
        try:
            failure_output = log_path.read_text(encoding="utf-8", errors="replace")
        except OSError as exc:
            msg = f"failed to read failure log: {exc}"
            print(json.dumps({"error": msg}, indent=2) if as_json else f"Error: {msg}")
            return 1

    packet = build_task_packet(
        repo_path=repo,
        goal=goal,
        checks=eff_checks,
        target_layer=layer,
        allowed_paths=allowed_paths,
        base_ref=eff_base,
        failure_output=failure_output,
        max_bytes=max_bytes,
    )
    if as_json:
        print(json.dumps(packet, indent=2, sort_keys=True))
    else:
        print(packet["markdown"], end="")
    return 0
