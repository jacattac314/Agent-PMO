#!/usr/bin/env python3
"""Read-only device checks over SSH for the Remote Control MVP.

Claude Code may run this script without a permission prompt (see
``remote-control/settings.json``) because it can only do two things:

* ``list``: show the device aliases in the local devices file.
* ``<alias> <check>``: run one fixed, read-only command on one device.

It never passes free text to the remote shell. Aliases and checks come from
fixed tables, and the SSH target comes from a local file that is not committed.
Anything else (restarting a service, editing a file) goes through a plain
``ssh`` command, which Claude Code always asks you to approve.
"""

from __future__ import annotations

import argparse
import json
import os
import re
import shlex
import subprocess
import sys
import time
from pathlib import Path

HERE = Path(__file__).resolve().parent
DEFAULT_DEVICES = HERE / "devices.json"
MAX_OUTPUT = 4000

ALIAS = re.compile(r"^[a-z0-9][a-z0-9-]{0,31}$")
# user@host or host, letters, digits, dots, underscores, hyphens. No leading
# hyphen, so a target can never be read by ssh as an option.
SSH_TARGET = re.compile(r"^(?!-)[A-Za-z0-9._-]+(@(?!-)[A-Za-z0-9._-]+)?$")

POSIX_CHECKS: dict[str, list[str]] = {
    "up": ["uptime"],
    "disk": ["df", "-h", "/"],
    "os": ["uname", "-srm"],
}
MACOS_CHECKS: dict[str, list[str]] = {
    **POSIX_CHECKS,
    "os": ["sw_vers"],
    "battery": ["pmset", "-g", "batt"],
}
WINDOWS_CHECKS: dict[str, str] = {
    "up": "powershell -NoProfile -Command \"(Get-CimInstance Win32_OperatingSystem).LastBootUpTime\"",
    "disk": "powershell -NoProfile -Command \"Get-PSDrive -PSProvider FileSystem | Format-Table Name,Used,Free -AutoSize\"",
    "os": "powershell -NoProfile -Command \"(Get-CimInstance Win32_OperatingSystem).Caption\"",
    "battery": "powershell -NoProfile -Command \"Get-CimInstance Win32_Battery | Format-Table EstimatedChargeRemaining,BatteryStatus -AutoSize\"",
}
CHECKS_BY_OS = {"macos": MACOS_CHECKS, "linux": POSIX_CHECKS, "windows": WINDOWS_CHECKS}


class DevstatError(Exception):
    """A request this script refuses to run."""


def load_devices(path: Path) -> dict[str, dict[str, str]]:
    """Load and validate the local devices file."""
    if not path.exists():
        raise DevstatError(
            f"No devices file at {path}. Copy devices.example.json to devices.json and fill it in."
        )
    data = json.loads(path.read_text(encoding="utf-8"))
    devices = data.get("devices")
    if not isinstance(devices, dict) or not devices:
        raise DevstatError("devices.json needs a non-empty \"devices\" object.")
    for alias, spec in devices.items():
        if not ALIAS.match(alias):
            raise DevstatError(f"Bad alias {alias!r}: use lowercase letters, digits and hyphens.")
        if not isinstance(spec, dict):
            raise DevstatError(f"Device {alias!r} must be an object.")
        if spec.get("os") not in CHECKS_BY_OS:
            raise DevstatError(f"Device {alias!r} needs os: one of {sorted(CHECKS_BY_OS)}.")
        if not SSH_TARGET.match(str(spec.get("ssh", ""))):
            raise DevstatError(f"Device {alias!r} has an unsafe or empty ssh target.")
    return devices


def build_command(devices: dict[str, dict[str, str]], alias: str, check: str) -> list[str]:
    """Return the exact ssh argv for one read-only check."""
    if alias not in devices:
        raise DevstatError(f"Unknown device {alias!r}. Known: {', '.join(sorted(devices))}.")
    spec = devices[alias]
    table = CHECKS_BY_OS[spec["os"]]
    if check not in table:
        raise DevstatError(f"Unknown check {check!r} for {spec['os']}. Known: {', '.join(sorted(table))}.")
    remote = table[check]
    remote_cmd = remote if isinstance(remote, str) else shlex.join(remote)
    return [
        "ssh",
        "-o", "BatchMode=yes",
        "-o", "ConnectTimeout=8",
        "-o", "StrictHostKeyChecking=yes",
        "--",
        spec["ssh"],
        remote_cmd,
    ]


def run(argv: list[str]) -> int:
    """Run the command and print a short, bounded report."""
    start = time.monotonic()
    try:
        proc = subprocess.run(argv, capture_output=True, text=True, timeout=30, check=False)
        code, out, err = proc.returncode, proc.stdout, proc.stderr
    except subprocess.TimeoutExpired:
        code, out, err = 124, "", "timed out after 30 s"
    except FileNotFoundError:
        code, out, err = 127, "", "ssh is not installed"
    ms = int((time.monotonic() - start) * 1000)
    print(f"exit={code} ms={ms}")
    if out:
        print(out[:MAX_OUTPUT].rstrip())
    if err:
        print("stderr: " + err[:MAX_OUTPUT].rstrip(), file=sys.stderr)
    return code


def main(args: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    parser.add_argument("alias", help="device alias from devices.json, or 'list'")
    parser.add_argument("check", nargs="?", help="one of: up, disk, os, battery")
    parser.add_argument("--dry-run", action="store_true", help="print the ssh command and stop")
    ns = parser.parse_args(args)
    path = Path(os.environ.get("AGENT_PMO_DEVICES", DEFAULT_DEVICES))
    try:
        devices = load_devices(path)
        if ns.alias == "list":
            for alias, spec in sorted(devices.items()):
                print(f"{alias}\t{spec['os']}\tchecks: {', '.join(sorted(CHECKS_BY_OS[spec['os']]))}")
            return 0
        if not ns.check:
            raise DevstatError("Name a check, for example: devstat.py macbook up")
        argv = build_command(devices, ns.alias, ns.check)
    except (DevstatError, json.JSONDecodeError) as exc:
        print(f"refused: {exc}", file=sys.stderr)
        return 2
    if ns.dry_run:
        print(shlex.join(argv))
        return 0
    return run(argv)


if __name__ == "__main__":
    raise SystemExit(main())
