"""Owner-run controlled certification, independent of an agent's claimed result.

No model calls, installation, network fetch, pushes or approval. Keep this
evaluator and the fixture commit under evaluator control, outside agent worktrees.
"""
from __future__ import annotations

import argparse
import hashlib
import json
import re
import sys
from pathlib import Path

from hermes.execution.preflight import probe_execution_sandbox
from hermes.verification import fresh_checkout, git_out
from hermes.worktree import run_trusted_checks

SHA = re.compile(r"[0-9a-f]{40}")
CASES = (
    "tests.test_execution_controller.TestHermesControllerAcceptance.test_01_02_03_synthetic_task_modifies_repo_runs_tests_and_verifies_commit",
    "tests.test_execution_controller.TestHermesControllerAcceptance.test_04_deliberate_failure_triggers_mandatory_corrective_action_and_retest",
    "tests.test_execution_controller.TestHermesControllerAcceptance.test_07_controller_restart_preserves_tasks_and_recovers_interrupted_runs",
    "tests.test_execution_controller.TestHermesControllerAcceptance.test_09_duplicate_tasks_cannot_execute_concurrently",
    "tests.test_execution_preflight.PreflightTests.test_missing_sandbox_blocks_without_dispatch_and_preserves_budget",
)
FIXTURES = tuple(sorted({"tests/__init__.py", *(case.split(".")[0] + "/" + case.split(".")[1] + ".py" for case in CASES)}))
ROUNDS = 3


def validate_inputs(repo: Path, candidate: str, trusted: str) -> dict[str, str]:
    """Resolve exact commits and reject candidate alterations of protected fixtures."""
    if not SHA.fullmatch(candidate) or not SHA.fullmatch(trusted):
        raise ValueError("Full lowercase 40-character commit IDs required")
    for sha in (candidate, trusted):
        if git_out(repo, "rev-parse", sha + "^{commit}") != sha:
            raise ValueError("Not an exact commit")
    digests = {}
    for name in FIXTURES:
        original = git_out(repo, "rev-parse", f"{trusted}:{name}")
        if git_out(repo, "rev-parse", f"{candidate}:{name}") != original:
            raise ValueError(f"Protected test fixture changed: {name}")
        digests[name] = original
    return digests


def graded_result(check: dict) -> bool:
    """A test skip, missing run or wrapper failure cannot count as a pass."""
    output = check.get("output", "")
    return (
        check.get("exit_code") == 0 and check.get("passed") is True
        and check.get("tests_run") == len(CASES)
        and check.get("sandbox_backend") in {"srt", "seatbelt"}
        and isinstance(output, str)
        and f"Ran {len(CASES)} tests" in output
        and re.search(r"(?m)^OK$", output) is not None
        and not re.search(r"\b(?:skipped|expected failures|unexpected successes)\b", output, re.I)
    )


def run_round(repo: Path, candidate: str, trusted: str, number: int) -> dict:
    """Execute evaluator-pinned checks from a fresh checkout; no live provider."""
    fixtures = validate_inputs(repo, candidate, trusted)
    readiness = probe_execution_sandbox()
    evidence = {"round": number, "commit": candidate, "fixture_commit": trusted,
                "fixture_blobs": fixtures, "kind": "controlled_fixture", "readiness": readiness}
    if not readiness["ready"] or readiness.get("backend") not in {"srt", "seatbelt"}:
        return {**evidence, "status": "blocked_environment", "passed": False}
    with fresh_checkout(repo, candidate) as checkout:
        # Import stdlib unittest before candidate paths; do not resolve it from
        # the candidate checkout. Candidate code under test is still not trusted.
        runner = (
            "import sys, unittest; from pathlib import Path; "
            "sys.path.insert(0, str(Path.cwd())); "
            "suite=unittest.TestLoader().loadTestsFromNames(sys.argv[1:]); "
            "r=unittest.TextTestRunner().run(suite); "
            "sys.exit(0 if r.wasSuccessful() and not r.skipped and "
            "not r.expectedFailures and not r.unexpectedSuccesses else 1)"
        )
        cmd = [sys.executable, "-I", "-W", "ignore", "-c", runner, *CASES]
        result = run_trusted_checks(checkout, [cmd], timeout=180, sandbox_mode="strict")["checks"][0]
        untouched = not git_out(checkout, "status", "--porcelain", "--untracked-files=no")
    passed = graded_result(result) and untouched
    return {**evidence, "status": "passed" if passed else "failed", "passed": passed,
            "test_evidence": result, "tracked_files_unchanged": untouched,
            "output_sha256": hashlib.sha256(result["output"].encode()).hexdigest()}


def certify(repo: Path, candidate: str, trusted: str) -> dict:
    results = []
    for number in range(1, ROUNDS + 1):
        result = run_round(repo, candidate, trusted, number)
        results.append(result)
        if not result["passed"]:
            break
    passed = sum(row["passed"] for row in results)
    return {"kind": "controlled_fixture_certification", "candidate": candidate,
            "required_rounds": ROUNDS, "passed_rounds": passed, "results": results,
            "certified_controlled": passed == ROUNDS, "live_agent_runs": 0,
            "live_certified": False}


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--repo", type=Path, required=True)
    parser.add_argument("--candidate", required=True)
    parser.add_argument("--trusted-fixtures", required=True)
    args = parser.parse_args()
    report = certify(args.repo.resolve(), args.candidate, args.trusted_fixtures)
    print(json.dumps(report, indent=2))
    return 0 if report["certified_controlled"] else 2


if __name__ == "__main__":
    raise SystemExit(main())
