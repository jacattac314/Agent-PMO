"""`hermes status` — report host sandbox runtimes, installed agent CLIs, repo status, and recent runs."""

from __future__ import annotations

import json
from pathlib import Path
from typing import Any

from hermes.adapters.base import detect_available_agents
from hermes.kernel.config import load_repo_config
from hermes.kernel.ontology import OntologyStore
from hermes.kernel.sandbox import detect_sandbox_runtime
from hermes.kernel.worktree import git_summary


def run_status_command(*, repo: str = ".", ledger_file: str | None = None, as_json: bool = False) -> int:
    repo_path = Path(repo).expanduser().resolve()
    cfg_path: str | None = None
    cfg_error: str | None = None
    eff_ledger = ledger_file
    eff_ontology: str | None = None
    try:
        cfg = load_repo_config(repo_path)
        cfg_path = str(cfg.source_path) if cfg.source_path else None
        if eff_ledger is None:
            eff_ledger = cfg.ledger
        eff_ontology = cfg.ontology
    except ValueError as exc:
        cfg_error = str(exc)

    recent_runs: list[dict[str, Any]] = []
    if eff_ledger:
        lp = Path(eff_ledger).expanduser().resolve()
        if lp.is_file():
            try:
                lines = lp.read_text(encoding="utf-8").splitlines()[-10:]
            except OSError:
                lines = []
            for line in lines:
                if line.strip():
                    try:
                        rec = json.loads(line)
                    except json.JSONDecodeError:
                        continue
                    if isinstance(rec, dict):
                        recent_runs.append(rec)

    ont_summary: dict[str, Any] = {"path": eff_ontology, "objects": 0, "corrupt_lines": 0}
    if eff_ontology:
        op = Path(eff_ontology).expanduser().resolve()
        if op.is_file():
            try:
                snap = OntologyStore(op).export_snapshot()
                ont_summary = {
                    "path": str(op),
                    "objects": len(snap.get("objects") or []),
                    "counts": snap.get("counts") or {},
                    "corrupt_lines": int(snap.get("corrupt_lines") or 0),
                }
            except OSError:
                pass

    data: dict[str, Any] = {
        "sandbox": detect_sandbox_runtime(),
        "agents": detect_available_agents(),
        "repo": git_summary(repo_path),
        "config": {"path": cfg_path, "error": cfg_error},
        "ontology": ont_summary,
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
        if cfg_path:
            print(f"Config: {cfg_path}")
        elif cfg_error:
            print(f"Config error: {cfg_error}")
        if ont_summary.get("objects"):
            print(f"Ontology objects: {ont_summary['objects']} (corrupt_lines={ont_summary.get('corrupt_lines', 0)})")
        if recent_runs:
            print(f"Recent ledger runs: {len(recent_runs)} (latest={recent_runs[-1].get('outcome')})")
    return 0
