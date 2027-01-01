"""Deterministic report formatters for `hermes verify` (GitHub PR cards, summaries)."""

from __future__ import annotations

from typing import Any

from hermes.verify.checks import VerificationReport

HERMES_PR_MARKER = "<!-- hermes-verify-card -->"


def _md_code_cell(text: str) -> str:
    cleaned = " ".join(str(text or "").splitlines()).replace("|", "\\|").replace("`", "'")
    return f"`{cleaned}`"


def format_github_pr_markdown(report: VerificationReport, *, base_ref: str = "") -> str:
    """Render a deterministic GitHub-Flavored Markdown verification card for PR comments and step summaries."""
    verdict = "VERIFIED" if report.passed else "REJECTED"
    badge = "PASS" if report.passed else "FAIL"
    base_short = (report.base_sha or "-")[:12]
    cand_short = (report.candidate_sha or "-")[:12]
    base_label = f"`{base_ref}` (`{base_short}`)" if base_ref else f"`{base_short}`"

    lines: list[str] = [
        HERMES_PR_MARKER,
        f"## Hermes Verification: **{verdict}** (`{badge}`)",
        "",
        f"- **Base:** {base_label}",
        f"- **Candidate SHA:** `{cand_short}`",
        f"- **Sandbox:** `{report.sandbox_mode}/{report.sandbox_backend}`",
        "",
        "### Verification Checks",
        "",
        "| Check | Result | Exit | Tests | Duration |",
        "| --- | --- | ---: | ---: | ---: |",
    ]
    if report.checks:
        for chk in report.checks:
            state = "PASS" if chk.get("passed") else "FAIL"
            exit_code = chk.get("exit_code", "-")
            tests_run = chk.get("tests_run", 0)
            dur = chk.get("duration_ms", 0)
            lines.append(f"| {_md_code_cell(chk.get('command', ''))} | **{state}** | {exit_code} | {tests_run} | {dur}ms |")
    else:
        lines.append("| *(no checks executed)* | **FAIL** | - | 0 | 0ms |")

    lines.extend(["", "### Anti-Cheat & Security Proof", ""])
    if report.original_test_checks:
        for ochk in report.original_test_checks:
            ostate = "PASS" if ochk.get("passed") else "FAIL"
            lines.append(
                f"- **Original Tests Re-Run:** **{ostate}** for {_md_code_cell(ochk.get('command', ''))} "
                f"(exit `{ochk.get('exit_code', '-')}`)"
            )
    else:
        lines.append("- **Original Tests Re-Run:** No existing test files were modified in this diff.")

    sc: dict[str, Any] = report.secret_scan or {}
    sc_state = "PASS" if sc.get("passed", True) else "FAIL"
    engine = sc.get("engine") or sc.get("scanner") or "builtin"
    findings = int(sc.get("finding_count", 0))
    lines.append(f"- **Secret Scan:** **{sc_state}** (`engine={engine}`, `findings={findings}`)")

    if report.problems:
        lines.extend(["", "### Blocking Problems", ""])
        for prob in report.problems:
            lines.append(f"- {prob}")

    if report.diff_stat:
        safe_stat = str(report.diff_stat).replace("```", "'''")
        lines.extend([
            "",
            "<details>",
            "<summary>Diff Summary</summary>",
            "",
            "```text",
            safe_stat,
            "```",
            "</details>",
        ])

    lines.extend(["", "_Verified deterministically by Hermes outside the coding agent._", ""])
    return "\n".join(lines)
