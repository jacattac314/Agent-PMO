#!/usr/bin/env python3
"""Verify public-repository hygiene and ADR/Runbook index consistency."""

from __future__ import annotations

import ipaddress
import json
import re
import subprocess
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent

FORBIDDEN_FILENAMES = re.compile(
    r"(^|/)\.env(\.|$)|(^|/)private\.json$|(^|/)\.hermes_node_token$|.*\.(pem|key|token)$|.*\.sqlite[^/]*$"
)
TS_NET_HOST = re.compile(r"([A-Za-z0-9_<>.-]+\.ts\.net)")
IPV4_CANDIDATE = re.compile(r"\b(\d{1,3}(?:\.\d{1,3}){3})\b")
ADR_FILE = re.compile(r"^(\d{4})-[a-z0-9-]+\.md$")
RUNBOOK_FILE = re.compile(r"^(\d{4})-[a-z0-9-]+\.md$")

SCANNED_EXTENSIONS = frozenset({
    ".md", ".yml", ".yaml", ".json", ".jsonc", ".txt", ".svg",
    ".py", ".js", ".html", ".swift", ".sh", ".rego", ".toml",
})

ALLOWED_TS_PLACEHOLDERS = {
    "<hub-host>.<tailnet>.ts.net",
    "<worker-host>.<tailnet>.ts.net",
    "example.ts.net",
    "mac-studio.tail12345.ts.net",
    "tail12345.ts.net",
    "mac.tail1234.ts.net",
}
ALLOWED_DOC_IPS = {"100.64.0.0", "100.101.2.3"}
TAILSCALE_CGNAT = ipaddress.ip_network("100.64.0.0/10")


def tracked_files() -> list[Path]:
    """Return all tracked and untracked non-ignored files, or fall back to walking ROOT."""
    try:
        out = subprocess.check_output(
            ["git", "ls-files", "--cached", "--others", "--exclude-standard"],
            cwd=ROOT,
            text=True,
            stderr=subprocess.DEVNULL,
        )
        return [ROOT / line for line in out.splitlines() if line.strip()]
    except (subprocess.CalledProcessError, FileNotFoundError):
        return [
            p for p in ROOT.rglob("*")
            if p.is_file() and ".git" not in p.parts
        ]


def check_hygiene(files: list[Path], *, root: Path = ROOT) -> list[str]:
    """Check for forbidden secret files, real .ts.net hosts, and Tailscale IPs."""
    errors: list[str] = []
    for path in files:
        rel = path.relative_to(root).as_posix()
        if FORBIDDEN_FILENAMES.search(rel) and not rel.endswith(".env.example"):
            errors.append(f"Forbidden secret/env file tracked: {rel}")

        if path.suffix not in SCANNED_EXTENSIONS or not path.is_file():
            continue

        text = path.read_text(encoding="utf-8", errors="replace")
        for match in TS_NET_HOST.finditer(text):
            host = match.group(1)
            if host not in ALLOWED_TS_PLACEHOLDERS and "<" not in host:
                errors.append(f"Non-placeholder Tailscale hostname in {rel}: {host}")

        for match in IPV4_CANDIDATE.finditer(text):
            raw_ip = match.group(1)
            try:
                addr = ipaddress.ip_address(raw_ip)
            except ValueError:
                continue
            if raw_ip not in ALLOWED_DOC_IPS and addr in TAILSCALE_CGNAT:
                errors.append(f"Tailscale CGNAT IP in {rel}: {raw_ip}")
    return errors


def check_index(folder: str, pattern: re.Pattern[str]) -> list[str]:
    """Verify every numbered ADR or Runbook is linked in its README.md."""
    errors: list[str] = []
    directory = ROOT / folder
    readme = directory / "README.md"
    if not readme.exists():
        return [f"Missing {folder}/README.md"]

    readme_text = readme.read_text(encoding="utf-8")
    for entry in sorted(directory.iterdir()):
        if not entry.is_file() or entry.name in {"README.md", "0000-template.md"}:
            continue
        if pattern.match(entry.name) and entry.name not in readme_text:
            errors.append(f"{folder}/{entry.name} is not listed in {folder}/README.md")
    return errors


def check_json_schemas() -> list[str]:
    """Verify all JSON files in schemas/ parse cleanly."""
    errors: list[str] = []
    schemas_dir = ROOT / "schemas"
    if not schemas_dir.exists():
        return errors
    for path in sorted(schemas_dir.glob("*.json")):
        try:
            json.loads(path.read_text(encoding="utf-8"))
        except json.JSONDecodeError as exc:
            errors.append(f"Invalid JSON in schemas/{path.name}: {exc}")
    return errors


def main() -> int:
    files = tracked_files()
    errors: list[str] = []
    errors.extend(check_hygiene(files))
    errors.extend(check_index("adrs", ADR_FILE))
    errors.extend(check_index("runbooks", RUNBOOK_FILE))
    errors.extend(check_json_schemas())

    if errors:
        print("Repository hygiene check FAILED:", file=sys.stderr)
        for err in errors:
            print(f"  - {err}", file=sys.stderr)
        return 1

    print(f"OK: checked {len(files)} files, ADR/Runbook indices, and schemas.")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
