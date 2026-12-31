"""`hermes status` — report host sandbox runtimes, installed agent CLIs, repo status, and recent runs."""

from __future__ import annotations

import json
from pathlib import Path
from typing import Any

from hermes.adapters.base import detect_available_agents
from hermes.kernel.sandbox import detect_sandbox_runtime
from hermes.kernel.worktree import git_summary


def run_status_command(*, repo: str = ".", ledger_file: str | None = None, as_json: bool = False) -> int:
    repo_path = Path(repo).expanduser().resolve()
    recent_runs: list[dict[str, Any]] = []
    if ledger_file:
        lp = Path(ledger_file).expanduser().resolve()
        if lp.is_file():
            for line in lp.read_text(encoding="utf-8").splitlines()[-10:]:
                if line.strip():
                    try:
                        recent_runs.append(json.loads(line))
                    except json.JSONDecodeError:
                        continue

    data: dict[str, Any] = {
        "sandbox": detect_sandbox_runtime(),
        "agents": detect_available_agents(),
        "repo": git_summary(repo_path),
        "recent_runs": recent_runs,
    }
    if as_json:
        print(json.dumps(data, indent=2))
    else:
        sb = data["sandbox"]
        print(f"Hermes Status | platform={sb['platform']} | sandbox={sb['preferred']} (srt={sb['srt_available']}, seatbelt={sb['seatbelt_available']})")
        agents = ", ".join(f"{k}={'installed' if v else 'missing'}" for k, v in data["agents"].items())
        print(f"Agents: {agents}")
        rp = data["repo"]
        print(f"Repo: git={rp['is_git']} branch={rp['branch'] or '-'} dirty={rp['dirty']} ({rp['dirty_files']} files)")
        if recent_runs:
            print(f"Recent ledger runs: {len(recent_runs)} (latest={recent_runs[-1].get('outcome')})")
    return 0
