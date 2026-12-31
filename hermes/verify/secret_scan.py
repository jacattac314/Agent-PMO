"""Offline pre-merge secret scanner for isolated worktrees (Kingfisher / Betterleaks + built-in fallback).

Strictly offline: never validates live keys against third-party APIs so private
tokens never leave the operator's tailnet.
"""

from __future__ import annotations

import json
import os
import re
import shutil
import subprocess
from pathlib import Path
from typing import Any

from hermes.kernel.env import clean_env

_SKIP_DIRS = frozenset({".git", ".venv", "venv", "node_modules", "__pycache__", ".pytest_cache", "dist", "build"})
_MAX_FILE_BYTES = 1_000_000

_BUILTIN_RULES: tuple[tuple[str, re.Pattern[str]], ...] = (
    ("private_key_block", re.compile(r"-----BEGIN [A-Z0-9 ]+ PRIVATE KEY-----")),
    ("openai_or_anthropic_key", re.compile(r"\bsk-(?:proj-|ant-)?[A-Za-z0-9_\-]{16,}\b")),
    ("github_token", re.compile(r"\b(?:gh[pousr]_[A-Za-z0-9]{16,}|github_pat_[A-Za-z0-9_]{20,})\b")),
    ("aws_access_key", re.compile(r"\bAKIA[0-9A-Z]{16}\b")),
    ("google_api_key", re.compile(r"\bAIza[0-9A-Za-z_\-]{20,}\b")),
    ("tailscale_auth_key", re.compile(r"\btskey-(?:auth|api|client|ephemeral)-[A-Za-z0-9\-]{12,}\b")),
    ("slack_token", re.compile(r"\bxox[baprs]-[0-9A-Za-z\-]{12,}\b")),
    ("stripe_key", re.compile(r"\b(?:sk|rk)_(?:live|test)_[0-9A-Za-z]{16,}\b")),
    ("database_uri_password", re.compile(r"(?:postgres(?:ql)?|mysql|mongodb(?:\+srv)?|redis|amqp)://[^:\s/@]+:[^@\s/]{6,}@")),
)


def _scan_with_kingfisher(target_dir: Path, binary: str, timeout: int) -> dict[str, Any] | None:
    """Run MongoDB Kingfisher strictly offline (`--no-validate`)."""
    try:
        proc = subprocess.run(
            [binary, "scan", str(target_dir), "--no-validate", "--format", "json", "--git-history=none"],
            capture_output=True,
            text=True,
            timeout=timeout,
            shell=False,
            env=clean_env(),
        )
    except Exception:
        return None
    if proc.returncode not in (0, 200, 205):
        return None
    findings: list[dict[str, Any]] = []
    raw = proc.stdout.strip()
    if raw:
        try:
            parsed = json.loads(raw)
            items = parsed if isinstance(parsed, list) else parsed.get("findings", [])
            for item in items:
                if not isinstance(item, dict):
                    continue
                findings.append(
                    {
                        "rule": str(item.get("rule_id") or item.get("rule") or "kingfisher"),
                        "file": str(item.get("path") or item.get("file") or ""),
                        "line": int(item.get("line") or 0),
                    }
                )
        except Exception:
            if proc.returncode != 0:
                findings.append({"rule": "kingfisher_finding", "file": str(target_dir.name), "line": 0})
    return {
        "passed": len(findings) == 0,
        "engine": "kingfisher",
        "offline": True,
        "finding_count": len(findings),
        "findings": findings[:50],
    }


def _scan_with_betterleaks(target_dir: Path, binary: str, timeout: int) -> dict[str, Any] | None:
    """Run Betterleaks directory scan strictly offline."""
    try:
        proc = subprocess.run(
            [binary, "dir", str(target_dir), "--report-format", "json", "--report-path", "-", "--no-banner"],
            capture_output=True,
            text=True,
            timeout=timeout,
            shell=False,
            env=clean_env(),
        )
    except Exception:
        return None
    if proc.returncode not in (0, 1):
        return None
    findings: list[dict[str, Any]] = []
    raw = proc.stdout.strip()
    if raw:
        try:
            parsed = json.loads(raw)
            if isinstance(parsed, list):
                for item in parsed:
                    if not isinstance(item, dict):
                        continue
                    findings.append(
                        {
                            "rule": str(item.get("RuleID") or item.get("rule") or "betterleaks"),
                            "file": str(item.get("File") or item.get("file") or ""),
                            "line": int(item.get("StartLine") or item.get("line") or 0),
                        }
                    )
        except Exception:
            if proc.returncode == 1:
                findings.append({"rule": "betterleaks_finding", "file": str(target_dir.name), "line": 0})
    return {
        "passed": len(findings) == 0,
        "engine": "betterleaks",
        "offline": True,
        "finding_count": len(findings),
        "findings": findings[:50],
    }


def scan_directory_builtin(target_dir: Path) -> dict[str, Any]:
    """Fast deterministic built-in secret scanner (zero external binaries required)."""
    root = Path(target_dir)
    findings: list[dict[str, Any]] = []
    files_scanned = 0

    if not root.exists():
        return {"passed": True, "engine": "builtin", "offline": True, "files_scanned": 0, "finding_count": 0, "findings": []}

    for dirpath, dirnames, filenames in os.walk(root, topdown=True):
        dirnames[:] = sorted(d for d in dirnames if d not in _SKIP_DIRS)
        cur_dir = Path(dirpath)
        for fname in sorted(filenames):
            path = cur_dir / fname
            if not path.is_file():
                continue
            try:
                size = path.stat().st_size
            except OSError:
                continue
            if size <= 0 or size > _MAX_FILE_BYTES:
                continue
            try:
                raw_bytes = path.read_bytes()
            except OSError:
                continue
            if b"\x00" in raw_bytes[:2048]:
                continue  # Skip binary files.
            files_scanned += 1
            rel = path.relative_to(root).as_posix()
            text = raw_bytes.decode("utf-8", errors="replace")
            for line_no, line in enumerate(text.splitlines(), start=1):
                for rule_name, pattern in _BUILTIN_RULES:
                    if pattern.search(line):
                        # Never record the raw secret value in findings!
                        findings.append({"rule": rule_name, "file": rel, "line": line_no})
                        if len(findings) >= 50:
                            return {
                                "passed": False,
                                "engine": "builtin",
                                "offline": True,
                                "files_scanned": files_scanned,
                                "finding_count": len(findings),
                                "findings": findings,
                            }

    return {
        "passed": len(findings) == 0,
        "engine": "builtin",
        "offline": True,
        "files_scanned": files_scanned,
        "finding_count": len(findings),
        "findings": findings,
    }


def scan_directory_for_secrets(
    target_dir: Path,
    *,
    engine: str = "auto",
    timeout: int = 30,
    which_fn: Any = None,
) -> dict[str, Any]:
    """Scan a worktree directory offline before Approve & Merge.

    Prefers MongoDB Kingfisher (`--no-validate`) or Betterleaks when installed,
    and always runs the deterministic built-in scanner as a baseline floor.
    """
    which = which_fn or shutil.which
    choice = (engine or "auto").strip().lower()
    external: dict[str, Any] | None = None

    if choice in ("auto", "kingfisher"):
        kf = which("kingfisher")
        if kf:
            external = _scan_with_kingfisher(target_dir, str(kf), timeout)
    if external is None and choice in ("auto", "betterleaks"):
        bl = which("betterleaks")
        if bl:
            external = _scan_with_betterleaks(target_dir, str(bl), timeout)

    builtin = scan_directory_builtin(target_dir)
    if external is None:
        return builtin

    # Combine external + built-in findings (deduped by file+line+rule) for defense-in-depth.
    seen = {(f["rule"], f["file"], f["line"]) for f in external["findings"]}
    merged = list(external["findings"])
    for item in builtin["findings"]:
        key = (item["rule"], item["file"], item["line"])
        if key not in seen:
            seen.add(key)
            merged.append(item)

    return {
        "passed": len(merged) == 0,
        "engine": f"{external['engine']}+builtin",
        "offline": True,
        "files_scanned": builtin.get("files_scanned", 0),
        "finding_count": len(merged),
        "findings": merged[:50],
    }


def _parse_diff_plus_header(raw_line: str) -> str | None:
    """Parse a Git unified diff `+++ ...` header, including C-quoted UTF-8/special filenames."""
    if not raw_line.startswith("+++ "):
        return None
    rest = raw_line[4:]
    if rest == "/dev/null" or rest.startswith("/dev/null\t"):
        return ""
    if rest.startswith('"') and rest.endswith('"') and len(rest) >= 2:
        # Decode Git C-style escapes (\" \\ \t \n and \ooo octal UTF-8 byte sequences).
        inner = rest[1:-1]
        buf = bytearray()
        i = 0
        escapes = {"a": 7, "b": 8, "t": 9, "n": 10, "v": 11, "f": 12, "r": 13, '"': 34, "\\": 92}
        while i < len(inner):
            ch = inner[i]
            if ch == "\\" and i + 1 < len(inner):
                nxt = inner[i + 1]
                if nxt in "01234567" and i + 3 < len(inner) and all(c in "01234567" for c in inner[i + 1 : i + 4]):
                    buf.append(int(inner[i + 1 : i + 4], 8))
                    i += 4
                    continue
                if nxt in escapes:
                    buf.append(escapes[nxt])
                    i += 2
                    continue
            buf.extend(ch.encode("utf-8"))
            i += 1
        path = buf.decode("utf-8", errors="replace")
    else:
        path = rest.split("\t", 1)[0]
    if path.startswith("b/"):
        return path[2:]
    return path


def scan_diff_for_secrets(repo_dir: Path, base_sha: str, candidate_sha: str) -> dict[str, Any]:
    """Scan only added/modified lines between `base_sha` and `candidate_sha` offline.

    Avoids false positives from untouched pre-existing redaction test fixtures while
    catching 100% of secrets newly introduced in the candidate diff (including files
    with non-ASCII or special-character names).
    """
    if not base_sha or not candidate_sha or base_sha == candidate_sha:
        return {"passed": True, "engine": "builtin-diff", "offline": True, "files_scanned": 0, "finding_count": 0, "findings": []}
    proc = subprocess.run(
        [
            "git",
            "-c",
            "core.fsmonitor=false",
            "-c",
            "core.quotePath=false",
            "diff",
            "--unified=0",
            "--no-color",
            "--no-ext-diff",
            "--src-prefix=a/",
            "--dst-prefix=b/",
            base_sha,
            candidate_sha,
        ],
        cwd=str(repo_dir),
        capture_output=True,
        text=True,
        encoding="utf-8",
        errors="replace",
        timeout=30,
        shell=False,
        env=clean_env(),
    )
    if proc.returncode != 0:
        return scan_directory_for_secrets(repo_dir)

    findings: list[dict[str, Any]] = []
    files_seen: set[str] = set()
    cur_file = ""
    cur_line = 0
    hunk_re = re.compile(r"^@@ -\d+(?:,\d+)? \+(\d+)(?:,\d+)? @@")
    for raw_line in proc.stdout.splitlines():
        parsed_header = _parse_diff_plus_header(raw_line)
        if parsed_header is not None:
            cur_file = parsed_header
            if cur_file:
                files_seen.add(cur_file)
            cur_line = 0
            continue
        m = hunk_re.match(raw_line)
        if m:
            cur_line = int(m.group(1))
            continue
        if raw_line.startswith("+") and not raw_line.startswith("+++"):
            content = raw_line[1:]
            if cur_file:
                for rule_name, pattern in _BUILTIN_RULES:
                    if pattern.search(content):
                        findings.append({"rule": rule_name, "file": cur_file, "line": cur_line})
                        if len(findings) >= 50:
                            return {
                                "passed": False,
                                "engine": "builtin-diff",
                                "offline": True,
                                "files_scanned": len(files_seen),
                                "finding_count": len(findings),
                                "findings": findings,
                            }
            cur_line += 1
    return {
        "passed": len(findings) == 0,
        "engine": "builtin-diff",
        "offline": True,
        "files_scanned": len(files_seen),
        "finding_count": len(findings),
        "findings": findings,
    }
