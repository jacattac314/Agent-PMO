"""A short live view of one app's window, right after an approved "open". macOS only.

Only the approved app's own front window is captured. Frames go to the signed-in phone and are not kept.
"""
from __future__ import annotations

import ctypes
import os
import subprocess
import tempfile
import threading
import time
from typing import Any, Callable

from .commands import Refused

READY_S = 3.0  # how long the view stays after the first frame
MAX_S = 20.0  # how long to wait for a window at all
Grab = Callable[[str], bytes | None]


class Live:
    """Decides when each view may be seen. It is kept in memory, so a restart ends every view."""

    def __init__(self, grab: Grab) -> None:
        self._grab = grab
        self._ends: dict[str, float] = {}
        self._shown: set[str] = set()
        self._lock = threading.Lock()

    def start(self, rid: str) -> None:
        now = time.monotonic()
        self._ends = {k: v for k, v in self._ends.items() if v > now} | {rid: now + MAX_S}
        self._shown &= set(self._ends)

    def stop(self, rid: str) -> None:
        self._ends.pop(rid, None)

    def is_open(self, rid: str) -> bool:
        return self._ends.get(rid, 0) > time.monotonic()

    def frame(self, rid: str, app: str) -> tuple[bytes | None, bool]:
        """(JPEG, or None while there is no window; whether this is the first frame)."""
        with self._lock:
            image = self._grab(app) if self.is_open(rid) else None
            first = bool(image) and rid not in self._shown
            if first:
                self._shown.add(rid)
                self._ends[rid] = min(self._ends[rid], time.monotonic() + READY_S)
            return image, first


def _program_of(pid: int) -> str:
    buffer = ctypes.create_string_buffer(4096)
    ctypes.CDLL("/usr/lib/libproc.dylib").proc_pidpath(pid, buffer, len(buffer))
    return os.fsdecode(buffer.value)


def _belongs_to(program: str | None, app: str) -> bool:
    bundle, found, _ = (program or "").partition(".app/")
    try:
        # samefile, because macOS keeps Safari at one path and links to it from /Applications.
        return bool(found) and os.path.samefile(bundle + ".app", app)
    except OSError:
        return False


def _front_window(quartz: Any, app: str) -> int | None:
    options = quartz.kCGWindowListOptionOnScreenOnly | quartz.kCGWindowListExcludeDesktopElements
    for window in quartz.CGWindowListCopyWindowInfo(options, quartz.kCGNullWindowID) or []:  # front to back
        size = window["kCGWindowBounds"]
        if window["kCGWindowLayer"] == 0 and size["Width"] >= 100 and size["Height"] >= 100:
            if _belongs_to(_program_of(window["kCGWindowOwnerPID"]), app):
                return int(window["kCGWindowNumber"])
    return None


def capture(app: str) -> bytes | None:
    """A small JPEG of the app's front window, or None if it has no window yet."""
    try:
        import Quartz
    except ImportError as exc:
        raise Refused("The live view isn't installed. Install hermes_exec/requirements.txt again on the Mac.") from exc
    if not Quartz.CGPreflightScreenCaptureAccess():
        Quartz.CGRequestScreenCaptureAccess()
        raise Refused("To see the live view, allow Screen Recording on the Mac in System Settings, Privacy & Security, "
                      "then restart Hermes Exec.")
    window = _front_window(Quartz, app)
    if window is None:
        return None
    with tempfile.TemporaryDirectory() as folder:  # private to this user, and gone when this returns
        shot, small = os.path.join(folder, "shot.jpg"), os.path.join(folder, "small.jpg")
        for argv in (["/usr/sbin/screencapture", "-x", "-o", f"-l{window}", "-t", "jpg", shot],
                     ["/usr/bin/sips", "-Z", "800", "-s", "formatOptions", "60", shot, "--out", small]):
            try:
                if subprocess.run(argv, capture_output=True, timeout=5).returncode or not os.path.exists(argv[-1]):
                    return None
            except (OSError, subprocess.TimeoutExpired):
                return None
        with open(small, "rb") as f:
            return f.read()
