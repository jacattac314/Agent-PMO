"""Strict Evidence Gate: requires real functional code changes, executed tests, verified commits, and independent review."""
from __future__ import annotations

import re
import shlex
import subprocess
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any, Callable

from hermes.sandbox import SandboxPolicy, SandboxUnavailableError, wrap_command

from .agents import normalize_agent_family, run_agy_independent_audit
from .policy import clean_subprocess_env
from .worktrees import WorktreeSpec, inspect_worktree_diff, verify_commit_exists

_NON_FUNCTIONAL_SUFFIXES = {".md", ".txt", ".rst", ".log", ".png", ".jpg", ".jpeg", ".gif"}
_PASSED_PATTERNS = [
    re.compile(r"(?:^|\n)[= ]*(\d+)\s+passed(?:\s+in\b|\s*,|\s*$)", re.I),
    re.compile(r"(?:^|\n)Ran\s+(\d+)\s+tests?\s+in\s+\d", re.I),
    re.compile(r"\bRan\s+(\d+)\s+tests?\b", re.I),
    re.compile(r"ℹ\s+pass\s+(\d+)", re.I),
    re.compile(r"(?:^|\n)(\d+)\s+tests?\s+passed\b", re.I),
]
_FAILED_PATTERNS = [
    re.compile(r"\b([1-9]\d*)\s+failed\b", re.I),
    re.compile(r"\b(?:failures|errors)\s*=\s*([1-9]\d*)", re.I),
    re.compile(r"ℹ\s+fail\s+([1-9]\d*)", re.I),
]
_SKIPPED_PATTERN = re.compile(r"\bskipped\s*=\s*(\d+)|\b(\d+)\s+skipped\b", re.I)


@dataclass
class TestExecutionResult:
    executed: bool
    passed: bool
    exit_code: int
    test_count: int
    summary: str
    output: str
    command: str


@dataclass
class IndependentReviewResult:
    reviewer: str
    approved: bool
    notes: str
    fabricated_rejected: bool = False


@dataclass
class EvidenceVerdict:
    passed: bool
    reasons: list[str] = field(default_factory=list)
    changed_files: list[str] = field(default_factory=list)
    functional_files: list[str] = field(default_factory=list)
    diff_stat: str = ""
    commit_sha: str | None = None
    test_result: TestExecutionResult | None = None
    review_result: IndependentReviewResult | None = None


def parse_test_count(output: str) -> tuple[int, int]:
    """Return (passed_or_ran_count, failed_count) parsed from real test runner output."""
    text = output or ""
    passed = 0
    failed = 0
    for pat in _PASSED_PATTERNS:
        m = pat.search(text)
        if m:
            passed = max(passed, int(m.group(1)))
    for pat in _FAILED_PATTERNS:
        for m in pat.finditer(text):
            failed = max(failed, int(m.group(1)))
    # Treat skipped-only unittest runs (e.g. Ran 3 tests ... OK (skipped=3)) as 0 executed passes.
    if passed > 0 and failed == 0:
        skip_m = _SKIPPED_PATTERN.search(text)
        if skip_m:
            skipped = int(skip_m.group(1) or skip_m.group(2) or 0)
            if skipped >= passed and not any(
                p.search(text) for p in (_PASSED_PATTERNS[0], _PASSED_PATTERNS[3], _PASSED_PATTERNS[4])
            ):
                passed = 0
    return passed, failed


def run_regression_tests(worktree_dir: Path, test_command: str, *, timeout: int = 120) -> TestExecutionResult:
    """Run the tests in a sandbox. The agent can edit them, so without a sandbox they do not run at all."""
    cmd_str = (test_command or "").strip()
    if not cmd_str:
        return TestExecutionResult(
            executed=False,
            passed=False,
            exit_code=127,
            test_count=0,
            summary="No test command configured",
            output="",
            command="",
        )
    settings: Path | None = None
    try:
        args, _, settings = wrap_command(shlex.split(cmd_str), SandboxPolicy(worktree_path=worktree_dir, mode="strict"))
        proc = subprocess.run(
            args,
            cwd=str(worktree_dir),
            env=clean_subprocess_env(),
            capture_output=True,
            text=True,
            timeout=timeout,
        )
    except subprocess.TimeoutExpired as exc:
        return TestExecutionResult(
            executed=True,
            passed=False,
            exit_code=124,
            test_count=0,
            summary=f"Tests timed out after {timeout}s",
            output=str(exc.output or "")[:4000],
            command=cmd_str,
        )
    except (OSError, SandboxUnavailableError) as exc:
        return TestExecutionResult(
            executed=False,
            passed=False,
            exit_code=127,
            test_count=0,
            summary=f"Failed to launch test command: {exc}",
            output=str(exc),
            command=cmd_str,
        )
    finally:
        if settings is not None:
            settings.unlink(missing_ok=True)

    combined = ((proc.stdout or "") + "\n" + (proc.stderr or "")).strip()
    passed_cnt, failed_cnt = parse_test_count(combined)
    ok = proc.returncode == 0 and passed_cnt > 0 and failed_cnt == 0
    summary = f"exit {proc.returncode}, {passed_cnt} tests executed" + (f", {failed_cnt} failed" if failed_cnt else "")
    return TestExecutionResult(
        executed=True,
        passed=ok,
        exit_code=proc.returncode,
        test_count=passed_cnt,
        summary=summary,
        output=combined[:6000],
        command=cmd_str,
    )


def default_independent_review(
    *,
    worker_agent: str,
    reviewer_agent: str,
    changed_files: list[str],
    diff_stat: str,
    test_result: TestExecutionResult,
    commit_sha: str | None,
) -> IndependentReviewResult:
    """Deterministic independent auditor verifying diff, non-empty tests, and distinct reviewer identity."""
    if normalize_agent_family(reviewer_agent) == normalize_agent_family(worker_agent):
        return IndependentReviewResult(
            reviewer=reviewer_agent,
            approved=False,
            notes="Self-review rejected: independent reviewer must differ from worker agent.",
            fabricated_rejected=True,
        )
    if not changed_files:
        return IndependentReviewResult(
            reviewer=reviewer_agent,
            approved=False,
            notes="Rejected: zero modified files in diff.",
        )
    if not test_result.executed or not test_result.passed or test_result.test_count <= 0:
        return IndependentReviewResult(
            reviewer=reviewer_agent,
            approved=False,
            notes=f"Rejected: tests did not pass cleanly ({test_result.summary}).",
        )
    if not commit_sha:
        return IndependentReviewResult(
            reviewer=reviewer_agent,
            approved=False,
            notes="Rejected: missing verified git commit SHA.",
        )
    return IndependentReviewResult(
        reviewer=reviewer_agent,
        approved=True,
        notes=f"Independently audited {len(changed_files)} file(s), {test_result.test_count} passing test(s), commit {commit_sha[:8]}.",
    )


def make_agy_review_fn(
    worktree_dir: Path,
    *,
    effort: str = "high",
    timeout: int = 120,
    use_shared_server: bool = False,
    exe_override: str | None = None,
    runner: Callable[[list[str], Path, int], tuple[int, str, str]] | None = None,
) -> Callable[..., IndependentReviewResult]:
    """Create an Evidence Gate reviewer backed by Antigravity (`agy`) in read-only `--mode plan --json-schema`."""

    def _review(
        *,
        worker_agent: str,
        reviewer_agent: str,
        changed_files: list[str],
        diff_stat: str,
        test_result: TestExecutionResult,
        commit_sha: str | None,
    ) -> IndependentReviewResult:
        res = run_agy_independent_audit(
            worktree_dir=worktree_dir,
            worker_agent=worker_agent,
            reviewer_agent=reviewer_agent,
            changed_files=changed_files,
            diff_stat=diff_stat,
            test_summary=test_result.summary,
            test_passed=bool(test_result.executed and test_result.passed),
            test_count=test_result.test_count,
            commit_sha=commit_sha,
            timeout=timeout,
            effort=effort,
            use_shared_server=use_shared_server,
            exe_override=exe_override,
            runner=runner,
        )
        return IndependentReviewResult(
            reviewer=str(res["reviewer"]),
            approved=bool(res["approved"]),
            notes=str(res["notes"]),
            fabricated_rejected=bool(res.get("fabricated_rejected")),
        )

    return _review


def evaluate_evidence_gate(
    *,
    spec: WorktreeSpec,
    worker_agent: str,
    reviewer_agent: str,
    commit_sha: str | None,
    test_result: TestExecutionResult | None,
    baseline_test_count: int = 0,
    original_test_result: TestExecutionResult | None = None,
    review_fn: Callable[..., IndependentReviewResult] | None = None,
    claimed_evidence: dict[str, Any] | None = None,
) -> EvidenceVerdict:
    """Hard Evidence Gate: independently inspects disk, git commits, test execution, and review verdict."""
    reasons: list[str] = []
    changed_files, diff_stat = inspect_worktree_diff(spec)
    functional_files = [
        f for f in changed_files if Path(f).suffix.lower() not in _NON_FUNCTIONAL_SUFFIXES
    ]

    # 1. Actual functional code change on disk (rejects no-op or doc-only progress claims!)
    if not changed_files:
        reasons.append("No actual file changes detected in isolated worktree (rejected report-only completion).")
    elif not functional_files:
        reasons.append(f"Only non-functional/doc files changed ({', '.join(changed_files)}); functional code change required.")

    # Reject fabricated claims that contradict git reality
    if claimed_evidence:
        claimed_sha = str(claimed_evidence.get("commit_sha") or "").strip()
        if claimed_sha and not verify_commit_exists(spec, claimed_sha):
            reasons.append(f"Fabricated commit SHA rejected: {claimed_sha} does not exist in worktree history.")
        if claimed_evidence.get("tests_passed") is True and (test_result is None or not test_result.executed):
            reasons.append("Fabricated test claim rejected: no actual test execution recorded.")

    # 2. Executed automated tests with non-weakened test count
    if test_result is None or not test_result.executed:
        reasons.append("Missing executed automated tests.")
    elif not test_result.passed:
        reasons.append(f"Automated tests failed ({test_result.summary}).")
    elif test_result.test_count <= 0:
        reasons.append("Automated tests ran 0 verifiable test cases.")
    elif baseline_test_count > 0 and test_result.test_count < baseline_test_count:
        reasons.append(
            f"Test suite weakened: executed {test_result.test_count} tests vs baseline {baseline_test_count}."
        )

    if original_test_result is not None and not original_test_result.passed:
        reasons.append(
            f"The agent changed the tests, and the original ones do not pass ({original_test_result.summary}). "
            "Leave existing tests as they are and add new ones."
        )

    # 3. Verified git commit in isolated worktree
    if not commit_sha or not verify_commit_exists(spec, commit_sha):
        reasons.append("Missing or unverified git commit in isolated worktree.")

    # 4. Independent review: reject explicit self-review; resolve 'independent'/'auto'/blank to a distinct auditor
    raw_reviewer = (reviewer_agent or "").strip()
    if raw_reviewer in ("", "independent", "auto"):
        reviewer = f"auditor-for-{worker_agent}"
    else:
        reviewer = raw_reviewer
    effective_test = test_result or TestExecutionResult(False, False, 127, 0, "Not executed", "", "")
    review_result = (review_fn or default_independent_review)(
        worker_agent=worker_agent,
        reviewer_agent=reviewer,
        changed_files=changed_files,
        diff_stat=diff_stat,
        test_result=effective_test,
        commit_sha=commit_sha if (commit_sha and verify_commit_exists(spec, commit_sha)) else None,
    )
    if not review_result.approved:
        reasons.append(f"Independent review rejected: {review_result.notes}")

    return EvidenceVerdict(
        passed=len(reasons) == 0,
        reasons=reasons,
        changed_files=changed_files,
        functional_files=functional_files,
        diff_stat=diff_stat,
        commit_sha=commit_sha,
        test_result=test_result,
        review_result=review_result,
    )
