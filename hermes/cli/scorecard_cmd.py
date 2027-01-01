"""`hermes scorecard` — Agent Reliability Scorecard across agents and repositories."""

from __future__ import annotations

import json
from pathlib import Path

from hermes.control.scorecard import compute_reliability_scorecard
from hermes.kernel.config import load_repo_config


def run_scorecard_command(
    *,
    repo: str = ".",
    ledger_file: str | None = None,
    ontology_file: str | None = None,
    filter_repo: str = "",
    as_json: bool = False,
) -> int:
    """Print deterministic reliability metrics comparing agents and repositories."""
    repo_path = Path(repo).expanduser().resolve()
    try:
        cfg = load_repo_config(repo_path)
    except (ValueError, OSError) as exc:
        if as_json:
            print(json.dumps({"ok": False, "error": str(exc)}, indent=2))
        else:
            print(f"Error: {exc}")
        return 1

    eff_ledger = ledger_file if ledger_file is not None else cfg.ledger
    eff_ontology = ontology_file if ontology_file is not None else cfg.ontology
    ledger_path = Path(eff_ledger).expanduser().resolve() if eff_ledger else (repo_path / ".hermes" / "runs.jsonl")
    ontology_path = Path(eff_ontology).expanduser().resolve() if eff_ontology else (repo_path / ".hermes" / "ontology.jsonl")

    data = compute_reliability_scorecard(ledger_path, ontology_path, repo_filter=filter_repo)
    if as_json:
        print(json.dumps(data, indent=2))
        return 0

    s = data["summary"]
    scope = f" [{data['repo_filter']}]" if data.get("repo_filter") else ""
    print(
        f"Hermes Agent Reliability Scorecard{scope}: "
        f"{s['total_tasks']} tasks | verified {s['verified_rate_pct']}% | "
        f"1st-pass {s['first_pass_rate_pct']}% | merged {s['merged_tasks']} | "
        f"anti-cheat catches {s['anti_cheat_catches']} | secret blocks {s['secret_blocks']}"
    )
    if not data["by_agent"]:
        print("  (no runs recorded yet)")
        return 0
    print(f"  {'AGENT':<12} {'TASKS':>5} {'1ST-PASS':>9} {'VERIFIED':>9} {'MERGED':>6} {'CHEAT':>5} {'SECRETS':>7} {'AVG_ATT':>7}")
    for row in data["by_agent"]:
        print(
            f"  {row['agent']:<12} {row['total_tasks']:>5} "
            f"{row['first_pass_rate_pct']:>8.1f}% {row['verified_rate_pct']:>8.1f}% "
            f"{row['merged_tasks']:>6} {row['anti_cheat_catches']:>5} "
            f"{row['secret_blocks']:>7} {row['avg_attempts']:>7.2f}"
        )
    return 0
