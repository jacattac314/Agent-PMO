"""Run operator-configured checks in trusted checklist projects."""
from __future__ import annotations

import json
import os
from pathlib import Path
import re
import signal
import subprocess
import sys
import tempfile
from typing import Any


def _git_short_sha(project: Path) -> str:
    try:
        res = subprocess.run(
            ["git", "rev-parse", "--short", "HEAD"],
            cwd=project,
            capture_output=True,
            text=True,
            timeout=5,
        )
        return res.stdout.strip() if res.returncode == 0 else ""
    except Exception:
        return ""


def _parse_test_count(results: list[dict[str, Any]]) -> int:
    total = 0
    for r in results:
        out = str(r.get("output") or "")
        m = re.search(r"(\d+)\s+passed", out)
        if m:
            total += int(m.group(1))
        elif r.get("exit_code") == 0:
            total += 1
    return total


def configured_checks(project: Path) -> list[list[str]]:
    """Only the service operator supplies commands, never checklist or agent text."""
    try:
        config = json.loads(os.environ.get("HERMES_PROJECT_CHECKS", "{}"))
    except json.JSONDecodeError as exc:
        raise RuntimeError("Invalid JSON in HERMES_PROJECT_CHECKS") from exc
    if not isinstance(config, dict):
        raise RuntimeError("HERMES_PROJECT_CHECKS must map absolute project paths to command lists")
    commands = config.get(str(project), [])
    if not isinstance(commands, list) or any(
        not isinstance(argv, list) or not argv or
        not all(isinstance(arg, str) and "\0" not in arg for arg in argv) or not argv[0]
        for argv in commands
    ):
        raise RuntimeError(f"Invalid HERMES_PROJECT_CHECKS command list for {project}")
    return commands


def auto_detect_checks(project: Path) -> list[list[str]]:
    """Infer safe local test commands when HERMES_PROJECT_CHECKS has no explicit entry."""
    explicit = configured_checks(project)
    if explicit:
        return explicit
    if (project / "pyproject.toml").is_file() or (project / "tests").is_dir():
        for cand in (
            project / ".venv" / "bin" / "pytest",
            Path(__file__).resolve().parent / ".venv" / "bin" / "pytest",
            Path(sys.executable).parent / "pytest",
        ):
            if cand.is_file():
                return [[str(cand), "-q"]]
    pkg = project / "package.json"
    if pkg.is_file():
        try:
            scripts = json.loads(pkg.read_text(encoding="utf-8")).get("scripts") or {}
            if "test" in scripts and "no test specified" not in str(scripts["test"]).lower():
                return [["npm", "test"]]
        except Exception:  # noqa: BLE001
            pass
    return []


def _run(project: Path, argv: list[str], timeout: int) -> dict[str, Any]:
    env = {k: os.environ[k] for k in ("HOME", "PATH", "LANG", "TMPDIR") if k in os.environ}
    with tempfile.TemporaryFile() as log:
        try:
            proc = subprocess.Popen(
                argv, cwd=project, env=env, stdin=subprocess.DEVNULL,
                stdout=log, stderr=subprocess.STDOUT, start_new_session=True,
            )
        except OSError as exc:
            return {"command": argv, "exit_code": None, "output": str(exc)}
        try:
            code = proc.wait(timeout=timeout)
        except subprocess.TimeoutExpired:
            try:
                os.killpg(proc.pid, signal.SIGKILL)
            except ProcessLookupError:
                pass
            proc.wait()
            return {"command": argv, "exit_code": None, "output": f"Timed out after {timeout}s"}
        log.seek(max(0, log.tell() - 4096))
        return {"command": argv, "exit_code": code, "output": log.read(4096).decode(errors="replace").strip()}


def run_checks(project: Path, commands: list[list[str]], timeout: int) -> dict[str, Any]:
    results = [_run(project, argv, timeout) for argv in commands]
    failed = [r for r in results if r["exit_code"] != 0]
    summary = f"{len(results) - len(failed)}/{len(results)} checks passed"
    if failed:
        first = failed[0]
        summary += f" — {' '.join(first['command'])} failed (exit {first['exit_code']})"
    first_cmd = " ".join(results[0]["command"]) if results else ""
    exit_code = 0 if not failed else failed[0].get("exit_code")
    return {
        "passed": not failed,
        "summary": summary,
        "checks": results,
        "command": first_cmd,
        "exit_code": exit_code,
        "test_count": _parse_test_count(results),
        "commit_sha": _git_short_sha(project),
    }
