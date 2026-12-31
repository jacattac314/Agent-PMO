"""`hermes packet` — build a bounded context packet for a fresh agent window."""
from __future__ import annotations

import json
from pathlib import Path

from hermes.kernel.packet import DEFAULT_MAX_PACKET_BYTES, build_task_packet


def run_packet_command(
    *,
    goal: str,
    repo: str,
    checks: list[str],
    layer: str = "",
    allowed_paths: list[str] | None = None,
    base_ref: str = "HEAD",
    failure_log: str | None = None,
    max_bytes: int = DEFAULT_MAX_PACKET_BYTES,
    as_json: bool = False,
) -> int:
    failure_output = ""
    if failure_log:
        log_path = Path(failure_log).expanduser().resolve()
        if log_path.is_file():
            failure_output = log_path.read_text(encoding="utf-8", errors="replace")

    packet = build_task_packet(
        repo_path=repo,
        goal=goal,
        checks=checks,
        target_layer=layer,
        allowed_paths=allowed_paths,
        base_ref=base_ref,
        failure_output=failure_output,
        max_bytes=max_bytes,
    )
    if as_json:
        print(json.dumps(packet, indent=2, sort_keys=True))
    else:
        print(packet["markdown"], end="")
    return 0
