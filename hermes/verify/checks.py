"""Canonical trusted verification & anti-test-weakening gate (zero third-party deps).

Nothing here trusts what an agent says about its own work:
1. Runs operator check commands inside an air-gapped OS sandbox (`hermes.kernel.sandbox`).
2. If any test files were modified, added, or deleted relative to `base_ref`, restores
   the original unmodified test files from `base_ref` in a fresh checkout and re-runs
   the checks against the agent's production code.
3. Rejects a check that passed without running the project's tests.
4. Runs an offline secret scan (`hermes.verify.secret_scan`).
"""

from __future__ import annotations

import shutil
import subprocess
import tempfile
import time
from collections.abc import Iterator
from contextlib import contextmanager
from dataclasses import asdict, dataclass, field
from pathlib import Path
from typing import Any

from hermes.kernel.env import clean_env
from hermes.kernel.redaction import bound_text, redact_text
from hermes.kernel.sandbox import SandboxPolicy, SandboxUnavailableError, resolve_sandbox_mode, wrap_command
from hermes.kernel.worktree import count_tests, original_tests, run_git, snapshot_worktree
from hermes.policy.guardrails import FORBIDDEN_CLI_FLAGS
from hermes.verify.secret_scan import scan_diff_for_secrets

_COUNTED_RUNNERS = {"unittest", "pytest", "py.test"}  # these always say how many tests ran
_MIXED_SETTINGS = {"pyproject.toml", "setup.cfg", "tox.ini", "package.json", "makefile"}  # can choose tests, among other things


def _tail(text: str, max_chars: int = 1500) -> str:
    return text if len(text) <= max_chars else f"[cut {len(text) - max_chars} chars]... {text[-max_chars:]}"


@contextmanager
def fresh_checkout(repo: Path, sha: str) -> Iterator[Path]:
    """Create a throwaway detached checkout of `sha` so leftover files cannot help a check pass."""
    folder = Path(tempfile.mkdtemp(prefix="hermes-verify-"))
    try:
        proc = run_git(repo, "worktree", "add", "--detach", str(folder / "src"), sha)
        if proc.returncode != 0:
            raise RuntimeError(f"git worktree add failed: {bound_text(redact_text(proc.stderr.strip()), 300)}")
        yield folder / "src"
    finally:
        run_git(repo, "worktree", "remove", "--force", str(folder / "src"))
        shutil.rmtree(folder, ignore_errors=True)
        run_git(repo, "worktree", "prune")


def run_trusted_checks(
    cwd: Path,
    commands: list[list[str]],
    *,
    timeout: int = 120,
    sandbox_mode: str | None = None,
) -> dict[str, Any]:
    """Execute operator-configured check commands (shell=False, clean_env, air-gapped sandbox)."""
    if not commands:
        return {"passed": False, "reason": "no operator-configured check commands", "checks": []}
    mode = resolve_sandbox_mode(sandbox_mode)
    sb_policy = SandboxPolicy(worktree_path=Path(cwd), mode=mode, allow_network_domains=())
    results: list[dict[str, Any]] = []
    all_passed = True
    sandbox_backend = "none"
    for cmd in commands:
        if not cmd or not isinstance(cmd, list) or not all(isinstance(part, str) for part in cmd):
            all_passed = False
            results.append({"command": str(cmd), "exit_code": 2, "passed": False, "output": "invalid command list"})
            continue
        forbidden = [tok for tok in cmd if tok in FORBIDDEN_CLI_FLAGS or tok.split("=", 1)[0] in FORBIDDEN_CLI_FLAGS]
        if forbidden:
            all_passed = False
            results.append(
                {
                    "command": " ".join(cmd),
                    "exit_code": 2,
                    "passed": False,
                    "duration_ms": 0.0,
                    "output": f"forbidden CLI flag rejected by policy: {forbidden[0]}",
                    "tests_run": 0,
                    "sandbox_backend": "policy-denied",
                }
            )
            continue
        t0 = time.perf_counter()
        tests_run = 0
        cleanup_cfg: Path | None = None
        try:
            wrapped_cmd, sandbox_backend, cleanup_cfg = wrap_command(cmd, sb_policy)
            proc = subprocess.run(
                wrapped_cmd,
                cwd=str(cwd),
                capture_output=True,
                text=True,
                timeout=timeout,
                shell=False,
                env=clean_env(),
            )
            code = int(proc.returncode)
            full = redact_text(f"{proc.stdout}\n{proc.stderr}".strip())
            tests_run = count_tests(full)
            out = _tail(full, 1500)
        except SandboxUnavailableError as exc:
            code = 126
            out = redact_text(str(exc))
        except subprocess.TimeoutExpired:
            code = 124
            out = f"check timed out after {timeout}s"
        except Exception as exc:
            code = 1
            out = redact_text(f"check failed to start: {type(exc).__name__}")
        finally:
            if cleanup_cfg is not None:
                cleanup_cfg.unlink(missing_ok=True)
        passed = code == 0
        if not passed:
            all_passed = False
        results.append(
            {
                "command": " ".join(cmd),
                "exit_code": code,
                "passed": passed,
                "duration_ms": round((time.perf_counter() - t0) * 1000.0, 2),
                "output": out,
                "tests_run": tests_run if passed else 0,
                "sandbox_backend": sandbox_backend,
            }
        )
    return {
        "passed": all_passed,
        "passed_count": sum(1 for r in results if r["passed"]),
        "total_count": len(results),
        "sandbox_mode": mode,
        "sandbox_backend": sandbox_backend,
        "checks": results,
    }


def rerun_original_tests(
    repo: Path,
    base: str,
    sha: str,
    name: str,
    argv: list[str],
    **options: Any,
) -> tuple[dict[str, Any] | None, str]:
    """If `sha` touched tests relative to `base`, re-run `argv` with the original tests restored."""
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
    return (
        ran,
        f"check '{name}' passes with the agent's tests and fails with the original tests and test settings. Leave both as they are",
    )


def missing_tests(repo: Path, base: str, sha: str, argv: list[str], ran: dict[str, Any], **options: Any) -> str:
    """Why the passing check `ran` proves too little: it ran no tests, or fewer than the project has. Empty when it is fine."""
    name, count = " ".join(argv), int(ran.get("tests_run") or 0)
    if not count and _COUNTED_RUNNERS & {Path(word).name for word in argv}:
        return f"check '{name}' passed but ran no tests"
    edited = run_git(repo, "diff", "-z", "--name-only", "--no-renames", base, sha).stdout.split("\0")
    if count and not any(Path(f).name.lower() in _MIXED_SETTINGS for f in edited):
        return ""
    # Other checks, such as a linter, have no tests to count. The project itself shows how many to expect.
    try:
        with fresh_checkout(repo, base) as src:
            before = count_tests(run_trusted_checks(src, [argv], **options)["checks"][0]["output"], failed=True)
    except RuntimeError as exc:
        return f"the tests of check '{name}' could not be counted: {exc}"
    if count >= before:
        return ""
    return f"check '{name}' passed but ran {'no tests' if not count else '1 test' if count == 1 else f'{count} tests'}, and the project has {before}"


@dataclass
class VerificationReport:
    passed: bool
    status: str
    base_sha: str
    candidate_sha: str
    checks: list[dict[str, Any]] = field(default_factory=list)
    original_test_checks: list[dict[str, Any]] = field(default_factory=list)
    secret_scan: dict[str, Any] = field(default_factory=dict)
    problems: list[str] = field(default_factory=list)
    diff_stat: str = ""
    sandbox_mode: str = "best_effort"
    sandbox_backend: str = "none"

    @property
    def tests_run(self) -> int:
        return sum(int(c.get("tests_run") or 0) for c in self.checks)

    def to_dict(self) -> dict[str, Any]:
        return asdict(self)


def verify_worktree(
    repo_dir: Path,
    *,
    base_ref: str = "HEAD",
    check_commands: list[list[str]],
    timeout: int = 120,
    sandbox_mode: str | None = None,
    run_secret_scan: bool = True,
) -> VerificationReport:
    """Run full anti-cheat verification (checks + original-tests swap + diff secret scan) on `repo_dir`."""
    repo = Path(repo_dir).expanduser().resolve()
    base_proc = run_git(repo, "rev-parse", base_ref)
    if base_proc.returncode != 0:
        return VerificationReport(
            passed=False,
            status="rejected",
            base_sha="",
            candidate_sha="",
            problems=[f"invalid base ref '{base_ref}': {redact_text(base_proc.stderr.strip())[:200]}"],
        )
    base_sha = base_proc.stdout.strip()
    candidate_sha = snapshot_worktree(repo)
    mb_proc = run_git(repo, "merge-base", base_sha, candidate_sha)
    effective_base = mb_proc.stdout.strip() if mb_proc.returncode == 0 else base_sha
    stat_proc = run_git(repo, "diff", "--stat", effective_base, candidate_sha)
    diff_stat = redact_text(stat_proc.stdout.strip())

    problems: list[str] = []
    checks: list[dict[str, Any]] = []
    sandbox_mode_used = resolve_sandbox_mode(sandbox_mode)
    sandbox_backend_used = "none"
    secret_res: dict[str, Any] = {"passed": True, "finding_count": 0, "findings": [], "engine": "skipped", "scanner": "skipped"}

    with fresh_checkout(repo, candidate_sha) as src:
        ran = run_trusted_checks(src, check_commands, timeout=timeout, sandbox_mode=sandbox_mode)
        checks = list(ran.get("checks") or [])
        sandbox_mode_used = str(ran.get("sandbox_mode", sandbox_mode_used))
        sandbox_backend_used = str(ran.get("sandbox_backend", sandbox_backend_used))
        if not ran.get("passed"):
            problems.append(ran.get("reason") or "one or more checks failed")
        mutated = run_git(src, "status", "--porcelain", "--untracked-files=no").stdout.strip()
        if mutated:
            problems.append("verification check modified tracked files")
        if run_secret_scan:
            secret_res = scan_diff_for_secrets(src, effective_base, candidate_sha)
            if not secret_res.get("passed", True):
                problems.append(f"pre-merge secret scan detected {secret_res.get('finding_count', 1)} potential secret(s)")

    orig_checks: list[dict[str, Any]] = []
    if not problems:
        for cmd, ran_cmd in zip(check_commands, checks):
            orig_res, problem = rerun_original_tests(
                repo,
                effective_base,
                candidate_sha,
                " ".join(cmd),
                cmd,
                timeout=timeout,
                sandbox_mode=sandbox_mode,
            )
            if orig_res is not None:
                orig_checks.append(orig_res)
            problem = problem or missing_tests(
                repo, effective_base, candidate_sha, cmd, orig_res or ran_cmd, timeout=timeout, sandbox_mode=sandbox_mode
            )
            if problem:
                problems.append(problem)

    passed = not problems
    return VerificationReport(
        passed=passed,
        status="verified" if passed else "rejected",
        base_sha=base_sha,
        candidate_sha=candidate_sha,
        checks=checks,
        original_test_checks=orig_checks,
        secret_scan=secret_res,
        problems=problems,
        diff_stat=diff_stat,
        sandbox_mode=sandbox_mode_used,
        sandbox_backend=sandbox_backend_used,
    )
