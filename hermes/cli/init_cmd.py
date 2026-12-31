"""`hermes init` — scaffold `.hermes.toml` and `.gitignore` entry for `.hermes/` state."""

from __future__ import annotations

import json
from pathlib import Path

from hermes.kernel.config import CONFIG_FILENAME, detect_repo_checks, load_repo_config, render_default_config


def _ensure_hermes_gitignored(repo_root: Path) -> bool:
    """Ensure `.hermes/` is ignored so local ledger/ontology files never dirty `git status`."""
    gi = repo_root / ".gitignore"
    if gi.is_symlink():
        raise ValueError(f"{gi} must not be a symlink")
    if gi.is_file():
        lines = [line.strip() for line in gi.read_text(encoding="utf-8", errors="ignore").splitlines()]
        if ".hermes/" in lines or ".hermes" in lines:
            return False
        existing = gi.read_text(encoding="utf-8")
        prefix = "" if (not existing or existing.endswith("\n")) else "\n"
        gi.write_text(f"{existing}{prefix}.hermes/\n", encoding="utf-8")
        return True
    gi.write_text(".hermes/\n", encoding="utf-8")
    return True


def run_init_command(
    *,
    repo: str = ".",
    agent: str = "claude",
    checks: list[str] | None = None,
    sandbox: str = "best_effort",
    force: bool = False,
    as_json: bool = False,
) -> int:
    """Initialize `.hermes.toml` in `repo` and add `.hermes/` to `.gitignore`."""
    repo_root = Path(repo).expanduser().resolve()
    if not repo_root.is_dir():
        msg = f"Repository directory does not exist: {repo_root}"
        print(json.dumps({"ok": False, "error": msg}, indent=2) if as_json else f"Error: {msg}")
        return 1

    cfg_path = repo_root / CONFIG_FILENAME
    if cfg_path.is_symlink():
        msg = f"{cfg_path} must not be a symlink"
        print(json.dumps({"ok": False, "error": msg}, indent=2) if as_json else f"Error: {msg}")
        return 1
    if cfg_path.exists() and not cfg_path.is_file():
        msg = f"{cfg_path} exists and is not a regular file"
        print(json.dumps({"ok": False, "error": msg}, indent=2) if as_json else f"Error: {msg}")
        return 1
    if cfg_path.is_file() and not force:
        msg = f"{cfg_path} already exists (pass --force to overwrite)"
        print(json.dumps({"ok": False, "error": msg}, indent=2) if as_json else f"Error: {msg}")
        return 1

    try:
        rendered = render_default_config(repo_root, agent=agent, checks=checks, sandbox=sandbox)
        cfg_path.write_text(rendered, encoding="utf-8")
        # Validate round-trip immediately so init never writes an unreadable config.
        parsed = load_repo_config(repo_root)
        gitignore_updated = _ensure_hermes_gitignored(repo_root)
    except (ValueError, OSError) as exc:
        print(json.dumps({"ok": False, "error": str(exc)}, indent=2) if as_json else f"Error: {exc}")
        return 1
    payload = {
        "ok": True,
        "config_path": str(cfg_path),
        "agent": parsed.agent,
        "checks": list(parsed.checks),
        "sandbox": parsed.sandbox,
        "ledger": parsed.ledger,
        "ontology": parsed.ontology,
        "gitignore_updated": gitignore_updated,
        "detected_checks": detect_repo_checks(repo_root),
    }
    if as_json:
        print(json.dumps(payload, indent=2))
    else:
        print(f"Initialized {cfg_path}")
        print(f"  agent   : {parsed.agent}")
        print(f"  checks  : {', '.join(parsed.checks)}")
        print(f"  sandbox : {parsed.sandbox}")
        print(f"  state   : .hermes/ ({'added to .gitignore' if gitignore_updated else 'already in .gitignore'})")
    return 0
