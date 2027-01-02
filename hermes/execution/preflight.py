"""Check the actual test sandbox before spending an execution attempt."""
from __future__ import annotations

import subprocess
import sys
import tempfile
from pathlib import Path
from typing import Any

from hermes.sandbox import SandboxPolicy, SandboxUnavailableError, wrap_command
from .policy import clean_subprocess_env


def probe_execution_sandbox() -> dict[str, Any]:
    """Launch a harmless, air-gapped probe using the same strict wrapper as tests.

    The inherited sandbox case uses the existing wrapper contract; this probe
    is readiness evidence, not independent certification of confinement.
    """
    config = None
    backend = "none"
    try:
        with tempfile.TemporaryDirectory(prefix="hermes-preflight-") as tmp:
            argv, backend, config = wrap_command(
                [sys.executable, "-I", "-c", "print('hermes-ready')"],
                SandboxPolicy(worktree_path=Path(tmp), mode="strict"),
            )
            result = subprocess.run(
                argv, cwd=tmp, env=clean_subprocess_env(),
                capture_output=True, text=True, timeout=15,
            )
            if result.returncode != 0 or result.stdout.strip() != "hermes-ready":
                return {"ready": False, "backend": backend,
                        "reason": "Strict sandbox probe did not complete successfully."}
            return {"ready": True, "backend": backend, "reason": ""}
    except SandboxUnavailableError:
        return {"ready": False, "backend": backend,
                "reason": "Strict sandbox unavailable: srt or macOS sandbox-exec required."}
    except (OSError, subprocess.TimeoutExpired) as exc:
        return {"ready": False, "backend": backend,
                "reason": f"Strict sandbox unavailable: {type(exc).__name__}"}
    finally:
        if config is not None:
            config.unlink(missing_ok=True)
