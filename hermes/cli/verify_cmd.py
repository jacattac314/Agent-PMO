"""`hermes verify` — standalone anti-cheat + secret-scan verification gate for any git repo."""

from __future__ import annotations

import json
import shlex
from pathlib import Path

from hermes.kernel.config import RepoConfig, load_repo_config, load_repo_config_from_ref
from hermes.verify.checks import VerificationReport, verify_worktree


def _emit_verify_error(msg: str, as_json: bool) -> int:
    print(json.dumps({"passed": False, "status": "rejected", "error": msg}, indent=2) if as_json else f"Error: {msg}")
    return 1


def _load_trusted_verify_config(repo: str, base: str | None) -> RepoConfig:
    """Load `.hermes.toml` from trusted `base` ref so PR branches cannot tamper with verification checks."""
    if base is not None:
        return load_repo_config_from_ref(repo, base)
    committed = load_repo_config_from_ref(repo, "HEAD")
    if committed.checks or committed.base or committed.sandbox or committed.timeout:
        return committed
    return load_repo_config(repo)


def run_verify_command(
    *,
    repo: str,
    base: str | None = None,
    checks: list[str] | None = None,
    sandbox_mode: str | None = None,
    timeout: int | None = None,
    no_secret_scan: bool = False,
    as_json: bool = False,
) -> int:
    """Verify a git checkout against original tests and offline secret scanning."""
    try:
        cfg = _load_trusted_verify_config(repo, base)
    except (ValueError, OSError) as exc:
        return _emit_verify_error(str(exc), as_json)

    eff_checks = list(checks) if checks else list(cfg.checks)
    if not eff_checks:
        return _emit_verify_error("no verification checks provided; pass --check or run `hermes init`", as_json)
    eff_base = base if base is not None else (cfg.base or "HEAD")
    eff_sandbox = sandbox_mode if sandbox_mode is not None else cfg.sandbox
    eff_timeout = timeout if timeout is not None else (cfg.timeout or 120)
    if eff_timeout < 1:
        return _emit_verify_error("timeout must be a positive integer (>= 1)", as_json)

    try:
        commands = [shlex.split(c) for c in eff_checks if c.strip()]
    except ValueError as exc:
        return _emit_verify_error(f"invalid --check command syntax: {exc}", as_json)
    if not commands:
        return _emit_verify_error("no non-empty verification checks provided", as_json)

    try:
        report: VerificationReport = verify_worktree(
            Path(repo),
            base_ref=eff_base,
            check_commands=commands,
            timeout=eff_timeout,
            sandbox_mode=eff_sandbox,
            run_secret_scan=not no_secret_scan,
        )
    except Exception as exc:
        return _emit_verify_error(f"verification failed: {exc}", as_json)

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
