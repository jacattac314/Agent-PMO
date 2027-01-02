"""Independent verification: what Hermes itself proves about a commit before a deliverable can clear.

Nothing here trusts what an agent says about its own work. Checks run in a fresh checkout of the exact commit, the
review must name that commit, and `clearance` lists every missing piece of evidence.
"""

from __future__ import annotations

import json
import re
import shutil
import tempfile
from contextlib import contextmanager
from pathlib import Path
from typing import Any, Iterator

from hermes.aeil import verify_manifest
from hermes.contract import STANDING, Contract, path_allowed
from hermes.execution.worktrees import original_tests
from hermes.redaction import bound_text, redact_text
from hermes.worktree import _run_git, run_trusted_checks

SHA = re.compile(r"[0-9a-f]{40}")


def last_json(text: str, required: str) -> dict[str, Any] | None:
    """The last JSON object in a reply that has the required key."""
    decoder, found, i = json.JSONDecoder(), None, 0
    while (i := (text or "").find("{", i)) >= 0:
        try:
            value, end = decoder.raw_decode(text, i)
        except ValueError:
            i += 1
            continue
        if isinstance(value, dict) and required in value:
            found = value
        i = end
    return found


def read_review(text: str, *, sha: str, criteria: list[str]) -> dict[str, Any]:
    """Read a reviewer's verdict. Anything unclear, incomplete or about another commit is not an approval."""
    reply = last_json(text, "verdict")
    if reply is None:
        return {"usable": False, "approved": False, "problems": ["the reviewer gave no readable verdict"], "findings": []}
    findings = [str(f)[:400] for f in reply.get("findings") or []] if isinstance(reply.get("findings"), list) else []
    if reply.get("reviewed_sha") != sha:
        return {"usable": False, "approved": False, "problems": ["the review does not name the exact commit"], "findings": findings}
    rows = {str(r.get("id", "")).upper(): r for r in reply.get("criteria") or [] if isinstance(r, dict)}
    problems = []
    for cid in criteria:
        row = rows.get(cid)
        if row is None:
            problems.append(f"{cid} was not reviewed")
        elif row.get("met") is not True:
            problems.append(f"{cid} is not met: {str(row.get('evidence', ''))[:300]}")
        elif not str(row.get("evidence") or "").strip():
            problems.append(f"{cid} was passed without evidence")
    if reply["verdict"] != "approve":
        problems.insert(0, "the reviewer rejected the work")
    return {
        "usable": True,
        "approved": not problems,
        "problems": problems,
        "findings": findings,
        "criteria": {c: str(rows[c].get("evidence", ""))[:300] for c in criteria if c in rows},
    }


def git_out(repo: Path, *args: str) -> str:
    proc = _run_git(repo, "-c", "core.hooksPath=/dev/null", *args)
    if proc.returncode != 0:
        raise RuntimeError(f"git {args[0]} failed: {bound_text(redact_text(proc.stderr.strip()), 300)}")
    return proc.stdout.strip()


@contextmanager
def fresh_checkout(repo: Path, sha: str) -> Iterator[Path]:
    """A throwaway checkout of one commit, so leftover files in an agent's folder cannot help it pass."""
    folder = Path(tempfile.mkdtemp(prefix="hermes-verify-"))
    try:
        git_out(repo, "worktree", "add", "--detach", str(folder / "src"), sha)
        yield folder / "src"
    finally:
        _run_git(repo, "worktree", "remove", "--force", str(folder / "src"))
        shutil.rmtree(folder, ignore_errors=True)
        _run_git(repo, "worktree", "prune")


def inspect_commit(repo: Path, base: str, sha: str, contract: Contract) -> dict[str, Any]:
    """Look at the real change between two commits: which files, which kinds, and whether they are in scope."""
    raw = git_out(repo, "diff", "--raw", "-z", "--no-renames", "--abbrev=40", base, sha).split("\0")
    files, problems = [], []
    for meta, path in zip(raw[::2], raw[1::2]):
        _, new_mode, *_ = meta.split()
        files.append(path)
        if not path_allowed(path, contract.allowed_paths):
            problems.append(f"{path} is outside the allowed paths")
        if new_mode in ("120000", "160000"):
            problems.append(f"{path} is a link, not a file")
        if new_mode == "000000" and contract.approved_by == STANDING:
            problems.append(f"{path} is deleted, which standing approval does not cover")
    if _run_git(repo, "merge-base", "--is-ancestor", base, sha).returncode != 0:
        problems.append("the commit does not build on the assigned starting point")
    return {
        "files": files,
        "problems": problems,
        "tree": git_out(repo, "rev-parse", f"{sha}^{{tree}}"),
        "stat": bound_text(git_out(repo, "diff", "--stat", base, sha), 1500),
    }


def rerun_original_tests(repo: Path, base: str, sha: str, name: str, argv: list[str], **options: Any) -> tuple[dict[str, Any] | None, str]:
    """If the commit touched tests, run the check with the ones the agent was given. Returns the result and what is wrong."""
    try:
        with fresh_checkout(repo, sha) as src, original_tests(src, base, sha, argv) as swapped:
            if not swapped:
                return None, ""
            ran = run_trusted_checks(src, [argv], **options)["checks"][0]
    except RuntimeError as exc:
        ran = {"command": " ".join(argv), "exit_code": 1, "passed": False, "output": str(exc)}
        return ran, f"the original tests of check '{name}' could not be put back"
    if ran["passed"]:
        return ran, ""
    return ran, f"check '{name}' passes with the agent's tests and fails with the original tests and test settings. Leave both as they are"


def run_checks(repo: Path, base: str, sha: str, contract: Contract, checks: dict[str, Any], timeout: int) -> dict[str, Any]:
    """Run each check on the commit. If the agent touched tests, the ones it was given must pass on its code too."""
    results: dict[str, Any] = {}
    problems = []
    for name in contract.checks:
        with fresh_checkout(repo, sha) as src:
            ran = run_trusted_checks(src, [checks[name]["argv"]], timeout=timeout)["checks"][0]
            if git_out(src, "status", "--porcelain", "--untracked-files=no"):
                ran["passed"] = False
                ran["output"] = "the check changed tracked files\n" + ran["output"]
        results[name] = ran
        if not ran["passed"]:
            problems.append(f"check '{name}' failed (exit {ran['exit_code']})")
    # A check marked "counts": false (an old suite, or Hermes's own acceptance tests) cannot stand in for new tests.
    tests = max((r.get("tests_run", 0) for n, r in results.items() if checks[n].get("counts", True)), default=0)
    if not problems and tests < contract.minimum_tests:
        problems.append(f"only {tests} tests ran and {contract.minimum_tests} are required")
    for name in contract.checks if not problems else []:
        ran, problem = rerun_original_tests(repo, base, sha, name, checks[name]["argv"], timeout=timeout)
        if ran:
            results[f"{name} (original tests)"] = ran
        if problem:
            problems.append(problem)
    return {"checks": results, "tests_run": tests, "problems": problems}


CAUSES = {
    "no_change": ("The agent finished without changing any file.", "Make the change the objective describes, inside the allowed paths."),
    "out_of_scope": ("The change touched files the contract does not allow.", "Undo every edit outside the allowed paths and keep the rest."),
    "checks_failed": ("The code does not do what the checks require.", "Fix the code so these checks pass. Do not change the checks."),
    "too_few_tests": ("The work is not covered by enough passing tests.", "Add tests for the untested behavior in the objective."),
    "review_rejected": ("The independent reviewer found a requirement that is not met.", "Fix each finding, then keep all checks passing."),
    "agent_error": ("The agent stopped before finishing.", "Start again from the current files and finish the objective."),
}


def diagnose(kind: str, detail: str) -> tuple[str, str]:
    """The likely cause and a concrete next step, with the evidence attached."""
    cause, action = CAUSES[kind]
    return f"{cause} {bound_text(detail, 500)}".strip(), f"{action}\nEvidence:\n{bound_text(detail, 1800)}"


def clearance(evidence: dict[str, Any], *, repo: Path, contract: Contract, contract_hash: str, evidence_dir: Path) -> list[str]:
    """Everything that stops a deliverable clearing. An empty list is the only way through."""
    missing: list[str] = []
    sha, base = str(evidence.get("commit_sha") or ""), str(evidence.get("base_sha") or "")
    if evidence.get("contract_hash") != contract_hash:
        missing.append("the contract changed after the work was verified")
    if contract.problems:
        missing.append(f"the contract is no longer ready: {contract.problems[0]}")
    if not SHA.fullmatch(sha) or not SHA.fullmatch(base):
        missing.append("no commit to verify")
    else:
        try:
            seen = inspect_commit(repo, base, sha, contract)
            missing += seen["problems"]
            if not seen["files"]:
                missing.append("the commit changes nothing")
        except RuntimeError:
            missing.append("the commit does not exist in the repository")
    checks = evidence.get("checks") or {}
    for name in dict.fromkeys([*contract.checks, *checks]):
        row = checks.get(name) or {}
        if row.get("passed") is not True or row.get("exit_code") != 0:
            missing.append(f"no passing result for check '{name}'")
    if not contract.checks:
        missing.append("no check proves this deliverable")
    if int(evidence.get("tests_run") or 0) < max(1, contract.minimum_tests):
        missing.append("not enough passing tests on record")
    review = evidence.get("review") or {}
    if review.get("approved") is not True or review.get("reviewed_sha") != sha:
        missing.append("no independent approval of this exact commit")
    if not evidence.get("reviewer") or evidence.get("reviewer") == evidence.get("agent"):
        missing.append("the reviewer is not independent")
    try:
        verify_manifest(
            evidence_dir,
            expected_manifest_sha256=evidence.get("manifest_sha256") or None,
        )
    except (ValueError, OSError) as exc:
        missing.append(f"the evidence files are incomplete or changed ({redact_text(str(exc))[:120]})")
    return missing
