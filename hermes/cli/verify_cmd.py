"""`hermes verify` — standalone anti-cheat + secret-scan verification gate for any git repo."""

from __future__ import annotations

import json
import shlex
import sys
from pathlib import Path

from hermes.kernel.config import RepoConfig, load_repo_config, load_repo_config_from_ref
from hermes.verify.checks import VerificationReport, verify_worktree
from hermes.verify.formatters import format_github_pr_markdown


def _write_report_file(report_file: str | None, content: str) -> None:
    if not report_file:
        return
    out_path = Path(report_file).expanduser().resolve()
    out_path.parent.mkdir(parents=True, exist_ok=True)
    out_path.write_text(content, encoding="utf-8")


def _emit_verify_error(msg: str, output_format: str, report_file: str | None = None) -> int:
    if output_format == "json":
        rendered = json.dumps({"passed": False, "status": "rejected", "error": msg}, indent=2)
    elif output_format == "github-pr":
        rendered = format_github_pr_markdown(
            VerificationReport(passed=False, status="rejected", base_sha="", candidate_sha="", problems=[msg])
        )
    else:
        rendered = f"Error: {msg}"
    print(rendered)
    try:
        _write_report_file(report_file, rendered + ("\n" if not rendered.endswith("\n") else ""))
    except OSError as exc:
        print(f"Warning: failed to write report file {report_file}: {exc}", file=sys.stderr)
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
    output_format: str = "text",
    report_file: str | None = None,
    as_json: bool = False,
) -> int:
    """Verify a git checkout against original tests and offline secret scanning."""
    eff_format = "json" if (as_json and output_format == "text") else output_format
    try:
        cfg = _load_trusted_verify_config(repo, base)
    except (ValueError, OSError) as exc:
        return _emit_verify_error(str(exc), eff_format, report_file)

    eff_checks = list(checks) if checks else list(cfg.checks)
    if not eff_checks:
        return _emit_verify_error(
            "no verification checks provided; pass --check or run `hermes init`",
            eff_format,
            report_file,
        )
    eff_base = base if base is not None else (cfg.base or "HEAD")
    eff_sandbox = sandbox_mode if sandbox_mode is not None else cfg.sandbox
    eff_timeout = timeout if timeout is not None else (cfg.timeout or 120)
    if eff_timeout < 1:
        return _emit_verify_error("timeout must be a positive integer (>= 1)", eff_format, report_file)

    try:
        commands = [shlex.split(c) for c in eff_checks if c.strip()]
    except ValueError as exc:
        return _emit_verify_error(f"invalid --check command syntax: {exc}", eff_format, report_file)
    if not commands:
        return _emit_verify_error("no non-empty verification checks provided", eff_format, report_file)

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
        return _emit_verify_error(f"verification failed: {exc}", eff_format, report_file)

    if eff_format == "json":
        rendered = json.dumps(report.to_dict(), indent=2)
    elif eff_format == "github-pr":
        rendered = format_github_pr_markdown(report, base_ref=eff_base)
    else:
        rendered = _format_human_report(report)
    print(rendered)
    try:
        _write_report_file(report_file, rendered + ("\n" if not rendered.endswith("\n") else ""))
    except OSError as exc:
        print(f"Warning: failed to write report file {report_file}: {exc}", file=sys.stderr)
    return 0 if report.passed else 1


def _format_human_report(report: VerificationReport) -> str:
    banner = "VERIFIED" if report.passed else "REJECTED"
    lines = [f"Hermes Verify: {banner} (sandbox={report.sandbox_mode}/{report.sandbox_backend})"]
    if report.diff_stat:
        lines.append(f"Diff:\n{report.diff_stat}")
    for c in report.checks:
        state = "PASS" if c.get("passed") else "FAIL"
        lines.append(f"  [{state}] {c.get('command')} (exit={c.get('exit_code')}, tests={c.get('tests_run', 0)}, {c.get('duration_ms', 0)}ms)")
    for c in report.original_test_checks:
        state = "PASS" if c.get("passed") else "FAIL"
        lines.append(f"  [{state}] ORIGINAL TESTS RE-RUN: {c.get('command')} (exit={c.get('exit_code')})")
    if report.secret_scan:
        sc = report.secret_scan
        sc_state = "PASS" if sc.get("passed", True) else "FAIL"
        engine = sc.get("engine") or sc.get("scanner") or "builtin"
        lines.append(f"  [{sc_state}] secret scan ({engine}, findings={sc.get('finding_count', 0)})")
    if report.problems:
        lines.append("Problems:")
        for p in report.problems:
            lines.append(f"  - {p}")
    return "\n".join(lines)


def _print_human_report(report: VerificationReport) -> None:
    print(_format_human_report(report))
