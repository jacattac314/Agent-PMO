"""`hermes console` — launch the live Palantir Foundry Operations Console for a repository."""

from __future__ import annotations

import importlib.util
import os
import subprocess
import sys
from pathlib import Path

from hermes.kernel.config import load_repo_config


def build_console_hub_argv(
    *,
    repo: str = ".",
    host: str = "127.0.0.1",
    port: int = 8765,
    db: str | None = None,
    ontology: str | None = None,
    ledger: str | None = None,
    allow_insecure_no_auth: bool = False,
) -> list[str]:
    """Construct validated `hermes.hub.main()` CLI arguments for a target repository."""
    if not (1 <= port <= 65535):
        raise ValueError("port must be between 1 and 65535")
    repo_root = Path(repo).expanduser().resolve()
    if not repo_root.is_dir():
        raise ValueError(f"Repository directory does not exist: {repo_root}")

    cfg = load_repo_config(repo_root)
    eff_ontology = ontology or cfg.ontology or str(repo_root / ".hermes" / "ontology.jsonl")
    eff_ledger = ledger or cfg.ledger or str(repo_root / ".hermes" / "runs.jsonl")
    eff_db = db or str(repo_root / ".hermes" / "hub.sqlite")

    argv = [
        "--host",
        host,
        "--port",
        str(port),
        "--db",
        eff_db,
        "--repo",
        str(repo_root),
        "--root",
        str(repo_root.parent),
        "--ontology",
        eff_ontology,
        "--ledger",
        eff_ledger,
    ]
    if allow_insecure_no_auth:
        argv.append("--allow-insecure-no-auth")
    return argv


def run_console_command(
    *,
    repo: str = ".",
    host: str = "127.0.0.1",
    port: int = 8765,
    db: str | None = None,
    ontology: str | None = None,
    ledger: str | None = None,
    allow_insecure_no_auth: bool = False,
) -> int:
    """Launch `hermes-hub` wired to `<repo>/.hermes/` ontology and run ledger."""
    missing = [pkg for pkg in ("fastapi", "uvicorn") if importlib.util.find_spec(pkg) is None]
    if missing:
        print(
            f"Error: missing optional server dependencies ({', '.join(missing)}). "
            'Install with: pip install "hermes-pmo[server]"',
            file=sys.stderr,
        )
        return 1

    try:
        hub_argv = build_console_hub_argv(
            repo=repo,
            host=host,
            port=port,
            db=db,
            ontology=ontology,
            ledger=ledger,
            allow_insecure_no_auth=allow_insecure_no_auth,
        )
    except (ValueError, OSError) as exc:
        print(f"Error: {exc}", file=sys.stderr)
        return 1

    if not os.environ.get("HERMES_ACCESS_TOKEN", "").strip() and not allow_insecure_no_auth:
        print(
            "Error: HERMES_ACCESS_TOKEN is not set. "
            "Export HERMES_ACCESS_TOKEN or pass --allow-insecure-no-auth for local development only.",
            file=sys.stderr,
        )
        return 2

    print(f"Launching Hermes Operations Console at http://{host}:{port}/ops")
    try:
        proc = subprocess.run([sys.executable, "-m", "hermes.hub", *hub_argv], check=False)
        return int(proc.returncode)
    except KeyboardInterrupt:
        return 0
