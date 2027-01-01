"""Canonical Hermes verification layer (anti-cheat original-test checks + offline secret scan)."""

from hermes.verify.checks import (
    VerificationReport,
    fresh_checkout,
    rerun_original_tests,
    run_trusted_checks,
    verify_worktree,
)
from hermes.verify.formatters import HERMES_PR_MARKER, format_github_pr_markdown
from hermes.verify.secret_scan import scan_directory_for_secrets

__all__ = [
    "HERMES_PR_MARKER",
    "VerificationReport",
    "format_github_pr_markdown",
    "fresh_checkout",
    "rerun_original_tests",
    "run_trusted_checks",
    "scan_directory_for_secrets",
    "verify_worktree",
]
