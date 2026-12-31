"""Canonical Hermes verification layer (anti-cheat original-test checks + offline secret scan)."""

from hermes.verify.checks import (
    VerificationReport,
    fresh_checkout,
    rerun_original_tests,
    run_trusted_checks,
    verify_worktree,
)
from hermes.verify.secret_scan import scan_directory_for_secrets

__all__ = [
    "VerificationReport",
    "fresh_checkout",
    "rerun_original_tests",
    "run_trusted_checks",
    "scan_directory_for_secrets",
    "verify_worktree",
]
