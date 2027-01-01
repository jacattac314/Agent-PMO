"""Deterministic report formatters for `hermes verify` (GitHub PR cards, summaries)."""

from __future__ import annotations

from typing import Any

from hermes.verify.checks import VerificationReport

HERMES_PR_MARKER = "<!-- hermes-verify-card -->"


def _md_code_cell(text: str) -> str:
    cleaned = " ".join(str(text or "").splitlines()).replace("|", "\\|").replace("`", "'")
    return f"`{cleaned}`"


def _md_single_line(text: str) -> str:
    return " ".join(str(text or "").splitlines()).strip()


def format_github_pr_markdown(report: VerificationReport, *, base_ref: str = "") -> str:
    """Render a deterministic GitHub-Flavored Markdown verification card for PR comments and step summaries."""
    verdict = "VERIFIED" if report.passed else "REJECTED"
    badge = "PASS" if report.passed else "FAIL"
    base_short = (report.base_sha or "-")[:12]
    cand_short = (report.candidate_sha or "-")[:12]
    safe_base_ref = _md_single_line(base_ref).replace("`", "'")
    base_label = f"`{safe_base_ref}` (`{base_short}`)" if safe_base_ref else f"`{base_short}`"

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
    elif report.passed:
        lines.append("- **Original Tests Re-Run:** No existing test files were modified in this diff.")
    else:
        lines.append("- **Original Tests Re-Run:** Skipped (earlier verification checks or setup failed).")

    sc: dict[str, Any] = report.secret_scan or {}
    if not sc:
        lines.append("- **Secret Scan:** **NOT RUN** (verification did not reach secret scanning)")
    else:
        engine = str(sc.get("engine") or sc.get("scanner") or "builtin")
        findings = int(sc.get("finding_count", 0))
        files_scanned = sc.get("files_scanned")
        files_part = f", `files_scanned={int(files_scanned)}`" if isinstance(files_scanned, int) else ""
        if engine == "skipped":
            lines.append(f"- **Secret Scan:** **SKIPPED** (`engine=skipped`{files_part}, `findings={findings}`)")
        else:
            sc_state = "PASS" if sc.get("passed", True) else "FAIL"
            lines.append(f"- **Secret Scan:** **{sc_state}** (`engine={engine}`{files_part}, `findings={findings}`)")
        finding_items = sc.get("findings") or []
        if isinstance(finding_items, list) and finding_items:
            for item in finding_items[:10]:
                if not isinstance(item, dict):
                    continue
                loc = f"{item.get('file', '?')}:{item.get('line', '?')}"
                rule = str(item.get("rule") or "secret")
                lines.append(f"  - {_md_code_cell(loc)} ({_md_code_cell(rule)})")
            if len(finding_items) > 10:
                lines.append(f"  - _...and {len(finding_items) - 10} more redacted finding(s)_")

    if report.problems:
        lines.extend(["", "### Blocking Problems", ""])
        for prob in report.problems:
            lines.append(f"- {_md_single_line(prob)}")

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
