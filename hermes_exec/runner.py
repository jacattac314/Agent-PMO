"""Run an approved envelope exactly as signed: no shell, fixed environment, no input, bounded output."""
from __future__ import annotations

import os
import signal
import subprocess
import tempfile
import time
from typing import Any

from .commands import Refused, file_sha256

MAX_OUTPUT = 20_000


def preflight(envelope: dict[str, Any]) -> None:
    """Refuse if the program or folder changed between the request and the approval."""
    if os.path.realpath(envelope["cwd"]) != envelope["cwd"] or not os.path.isdir(envelope["cwd"]):
        raise Refused("The project folder changed after you asked. Nothing ran.")
    try:
        same = file_sha256(envelope["argv"][0]) == envelope["exe_sha256"]
    except OSError:
        same = False
    if not same:
        raise Refused("The program changed after you asked. Nothing ran.")


def run(envelope: dict[str, Any]) -> tuple[int | None, str, float]:
    """Return (exit code, or None on timeout; output; milliseconds)."""
    start = time.perf_counter()
    with tempfile.TemporaryFile() as out:
        proc = subprocess.Popen(
            envelope["argv"], cwd=envelope["cwd"], env=envelope["env"], shell=False, start_new_session=True,
            stdin=subprocess.DEVNULL, stdout=out, stderr=subprocess.STDOUT,
        )
        try:
            code: int | None = proc.wait(timeout=envelope["timeout_s"])
        except subprocess.TimeoutExpired:
            code = None
            os.killpg(proc.pid, signal.SIGKILL)
            proc.wait()
        ms = (time.perf_counter() - start) * 1000
        size = out.seek(0, os.SEEK_END)
        out.seek(max(0, size - MAX_OUTPUT))
        text = out.read(MAX_OUTPUT).decode("utf-8", errors="replace")
    return code, ("[earlier output cut]\n" if size > MAX_OUTPUT else "") + text, ms
