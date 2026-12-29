"""Offline benchmark CLI; outputs only case IDs and scores, never raw transcripts."""
from __future__ import annotations

import json
import sqlite3
import sys
from pathlib import Path

from hermes.verify.benchmark import evaluate_database, inspect_scores


def run_benchmark_command(db: str, manifest: str, digest: str, arm: str | None) -> int:
    try:
        report = evaluate_database(Path(db), Path(manifest), digest)
        payload = inspect_scores(report, arm) if arm else report
    except (OSError, ValueError, TypeError, sqlite3.Error):
        print("Benchmark rejected: invalid manifest, incomplete export, or unreadable controller database.",
              file=sys.stderr)
        return 2
    print(json.dumps(payload, indent=2, sort_keys=True, allow_nan=False))
    return 0 if report["no_regressions"] else 1
