"""`hermes verify` — standalone anti-cheat + secret-scan verification gate for any git repo."""

from __future__ import annotations

import json
import shlex
from pathlib import Path

from hermes.verify.checks import VerificationReport, verify_worktree


def run_verify_command(
    *,
    repo: str,
    base: str,
    checks: list[str],
    sandbox_mode: str | None = None,
    timeout: int = 120,
    no_secret_scan: bool = False,
    as_json: bool = False,
) -> int:
    """Verify a git checkout against original tests and offline secret scanning."""
    commands = [shlex.split(c) for c in checks if c.strip()]
    report: VerificationReport = verify_worktree(
        Path(repo),
        base_ref=base,
        check_commands=commands,
        timeout=timeout,
        sandbox_mode=sandbox_mode,
        run_secret_scan=not no_secret_scan,
    )
    if as_json:
        print(json.dumps(report.to_dict(), indent=2))
    else:
        _print_human_report(report)
    return 0 if report.passed else 1


def _print_human_report(report: VerificationReport) -> None:
    banner = "VERIFIED" if report.passed else "REJECTED"
    print(f"Hermes Verify: {banner} (sandbox={report.sandbox_mode}/{report.sandbox_backend})")
    if report.diff_stat:
        print(f"Diff:\n{report.diff_stat}")
    for c in report.checks:
        state = "PASS" if c.get("passed") else "FAIL"
        print(f"  [{state}] {c.get('command')} (exit={c.get('exit_code')}, tests={c.get('tests_run', 0)}, {c.get('duration_ms', 0)}ms)")
    for c in report.original_test_checks:
        state = "PASS" if c.get("passed") else "FAIL"
        print(f"  [{state}] ORIGINAL TESTS RE-RUN: {c.get('command')} (exit={c.get('exit_code')})")
    if report.secret_scan:
        sc = report.secret_scan
        sc_state = "PASS" if sc.get("passed", True) else "FAIL"
        engine = sc.get("engine") or sc.get("scanner") or "builtin"
        print(f"  [{sc_state}] secret scan ({engine}, findings={sc.get('finding_count', 0)})")
    if report.problems:
        print("Problems:")
        for p in report.problems:
            print(f"  - {p}")
