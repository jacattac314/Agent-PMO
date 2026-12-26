"""Set this Mac up to run Hermes from Asana: one command, a few questions, then a background service.

    python3 -m hermes.connect          set up, or change the setup
    python3 -m hermes.connect status   what is running
    python3 -m hermes.connect key      show the access key for the operations page
    python3 -m hermes.connect stop     stop Hermes and keep it stopped
    python3 -m hermes.connect resume   lift the pause on standing approval
    python3 -m hermes.connect retry ID, cancel ID, brief
"""

from __future__ import annotations

import argparse
import getpass
import json
import os
import platform
import plistlib
import re
import secrets
import shutil
import subprocess
import sys
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path
from typing import Any, Callable

from hermes.pmo import make_agents, make_controller
from hermes.policy import PolicyEngine
from hermes.sandbox import CLAUDE_CONFINED, CODEX_CONFINED
from hermes.storage import HermesStore
from hermes.tracker import AsanaTracker, TrackerError
from hermes.worktree import WorktreeManager

LABEL = "com.hermes.pmo"
PORT = 8790  # an existing hub may already use 8765
REPO = Path(__file__).resolve().parent.parent
_CLAUDE = ["-p", *CLAUDE_CONFINED, "--no-session-persistence"]
# `acceptEdits` allows edits inside the copy. Naming Edit or Write here would allow them everywhere.
_EDIT = ["--permission-mode", "acceptEdits", "--allowedTools=Read,Glob,Grep,Bash(python3 -m unittest:*)"]
_READ = ["--allowedTools=Read,Glob,Grep", "--disallowedTools=Edit,Write,Bash"]


def claude(*model: str) -> dict[str, Any]:
    return {"family": "anthropic", "binary": "claude", "execute_args": [*_CLAUDE, *model, *_EDIT], "review_args": [*_CLAUDE, *model, *_READ]}


def choose_agents(found: Callable[[str], Any] = shutil.which) -> dict[str, Any]:
    """Two agents from different vendors when possible, otherwise two different models from one."""
    if not found("claude"):
        raise SystemExit("Claude Code is not installed. Install it, sign in, then run this again.")
    if found("codex"):
        return {"claude": claude(), "codex": {"family": "openai", "binary": "codex", "execute_args": ["exec", *CODEX_CONFINED],
                                              "review_args": ["exec", "--ignore-user-config", "--sandbox", "read-only"]}}
    return {"claude-sonnet": claude("--model", "sonnet"), "claude-opus": claude("--model", "opus")}


def make_config(project_id: str, stream_id: str, link: str, agents: dict[str, Any], project: str = REPO.name) -> dict[str, Any]:
    return {
        "tracker": "asana", "project_id": project_id, "owner": "mac", "heartbeat_seconds": 3600,
        "workstreams": {stream_id: project}, "links": {project: link} if link else {},
        "acceptance_folder": "acceptance",
        "checks": {"suite": {"argv": ["{python}", "-W", "ignore", "-m", "unittest", "discover", "-s", "tests"], "protects": []}},
        "standing_approval": {project: {"paths": ["assurance", "tests"], "max_tasks_per_day": 3, "pause_after_failures": 2}},
        "agents": agents,
    }


def save_private(path: Path, value: dict[str, Any]) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    path.parent.chmod(0o700)
    tmp = path.with_suffix(".tmp")
    tmp.unlink(missing_ok=True)
    with os.fdopen(os.open(tmp, os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600), "w", encoding="utf-8") as f:
        json.dump(value, f, indent=2)
    tmp.replace(path)


def service(home: Path, python: str = sys.executable, repo: Path = REPO) -> dict[str, Any]:
    """The background service. It holds no secrets: the hub reads those from a private file."""
    folders = [str(Path(p).parent) for p in (shutil.which(b) for b in ("claude", "codex", "git", "node", "python3")) if p]
    return {
        "Label": LABEL, "ProgramArguments": [python, "-m", "hermes.connect", "serve", "--home", str(home)], "WorkingDirectory": str(repo),
        "RunAtLoad": True, "KeepAlive": True, "ThrottleInterval": 30,
        "StandardOutPath": str(home / "hub.log"), "StandardErrorPath": str(home / "hub.log"),
        "EnvironmentVariables": {"PATH": ":".join(dict.fromkeys([*folders, "/opt/homebrew/bin", "/usr/local/bin", "/usr/bin", "/bin"]))},
    }


def launchctl(*args: str) -> int:
    return subprocess.run(["launchctl", *args], capture_output=True, text=True).returncode


def _agent_works(item: tuple[str, Any]) -> tuple[str, str]:
    name, agent = item
    reply = agent.plan("Reply with the single word READY.", project=REPO.name, cwd=str(REPO), timeout=120)
    return name, "" if reply.exit_code == 0 and "READY" in reply.output else (reply.error or reply.output or "no answer")[-300:]


def setup(home: Path, *, ask: Callable[[str], str] = input, secret: Callable[[str], str] = getpass.getpass,
          connect: Callable[..., Any] = AsanaTracker, agents: dict[str, Any] | None = None, start: bool = True) -> dict[str, Any]:
    env_file, config_file = home / "private.json", home / "pmo.json"
    private = json.loads(env_file.read_text(encoding="utf-8")) if env_file.is_file() else {}
    raw = ask("Asana project link or ID: ").strip()
    found = re.search(r"/project/(\d+)", raw) or re.search(r"/0/(\d+)", raw) or re.fullmatch(r"(\d+)", raw)
    if not found:
        raise SystemExit("That does not contain an Asana project ID.")
    project_id = found.group(1)
    token = secret("Asana access token (hidden" + (", Enter keeps the saved one" if private.get("ASANA_ACCESS_TOKEN") else "") + "): ").strip()
    token = token or private.get("ASANA_ACCESS_TOKEN", "")
    try:
        streams = [s for s in connect(project_id, token=token).workstreams() if not s.completed]
    except TrackerError as exc:
        raise SystemExit(f"Asana did not let Hermes in: {exc}") from None
    if not streams:
        raise SystemExit("That project has no open workstreams.")
    print(f"\nWorkstreams. Pick the one this repository ({REPO.name}) belongs to:")
    for i, s in enumerate(streams, 1):
        print(f"  {i}. {s.name}")
    pick = ask("Number: ").strip()
    if not pick.isdigit() or not 1 <= int(pick) <= len(streams):
        raise SystemExit("That is not one of the numbers.")
    link = ask("Pull request link to show beside results (optional): ").strip()
    phone = ask("Your own iMessage number or email for alerts (optional): ").strip()

    cfg = make_config(project_id, streams[int(pick) - 1].id, link if link.startswith("https://") else "", agents or choose_agents())
    print("\nChecking that each agent answers…")
    with ThreadPoolExecutor() as pool:
        broken = {n: why for n, why in pool.map(_agent_works, make_agents(cfg).items()) if why}
    if broken:
        raise SystemExit("\n".join(f"{n} did not answer. Sign in to it in Terminal, then run this again.\n  {why}" for n, why in broken.items()))

    private = {**private, "ASANA_ACCESS_TOKEN": token, "HERMES_ACCESS_TOKEN": private.get("HERMES_ACCESS_TOKEN") or secrets.token_urlsafe(24)}
    if phone:
        private["HERMES_IMESSAGE_TO"] = phone
    save_private(env_file, private)
    save_private(config_file, cfg)
    store = HermesStore(home / "hermes.sqlite")
    # Built once here so that a mistake in the config shows up now, not in a log.
    make_controller(cfg, store=store, policy=PolicyEngine(allowed_roots=[REPO.parent]), tracker=connect(project_id, token=token),
                    worktrees=WorktreeManager(store=store, worktree_root=home / "worktrees"), evidence_root=home / "evidence")
    state = store.get_heartbeat_state(REPO.name)
    state["enabled"] = True
    store.save_heartbeat_state(state)
    store.close()
    if start:
        start_service(home)
    return cfg


def start_service(home: Path) -> None:
    if platform.system() != "Darwin":
        print("The background service needs macOS. Run `python3 -m hermes.connect serve` to start the hub here.")
        return
    plist = Path.home() / "Library" / "LaunchAgents" / f"{LABEL}.plist"
    plist.parent.mkdir(parents=True, exist_ok=True)
    plist.write_bytes(plistlib.dumps(service(home)))
    domain = f"gui/{os.getuid()}"
    launchctl("bootout", f"{domain}/{LABEL}")
    launchctl("enable", f"{domain}/{LABEL}")
    if launchctl("bootstrap", domain, str(plist)) != 0:
        raise SystemExit(f"macOS did not start the service. Try again in a few seconds, or read {home / 'hub.log'}.")
    print(f"\nHermes is running and will start again after a restart.\nOpen http://127.0.0.1:{PORT}/ops\n"
          "Show the access key with: python3 -m hermes.connect key")


def _load(home: Path) -> None:
    os.environ.update(json.loads((home / "private.json").read_text(encoding="utf-8")))
    os.environ.update(HERMES_PMO_CONFIG=str(home / "pmo.json"), HERMES_HEARTBEAT_SCHEDULER_ENABLED="1")


def operate(home: Path, command: str, target: str) -> None:
    from hermes import pmo

    _load(home)
    sys.argv = ["hermes-pmo", command, target or REPO.name, "--root", str(REPO.parent), "--db", str(home / "hermes.sqlite")]
    pmo.main()


def serve(home: Path) -> None:
    from hermes import hub

    _load(home)
    sys.argv = ["hermes-hub", "--port", str(PORT), "--db", str(home / "hermes.sqlite"), "--root", str(REPO.parent)]
    hub.main()


def main() -> None:
    parser = argparse.ArgumentParser(description="Set up and run Hermes on this Mac")
    parser.add_argument("command", nargs="?", default="setup", choices=["setup", "serve", "status", "key", "stop", "resume", "retry", "cancel", "brief", "runs"])
    parser.add_argument("target", nargs="?", default="", help="task ID, for retry and cancel")
    parser.add_argument("--home", type=Path, default=Path.home() / ".hermes-pmo")
    args = parser.parse_args()
    if args.command == "setup":
        setup(args.home)
    elif args.command == "serve":
        serve(args.home)
    elif args.command in ("resume", "retry", "cancel", "brief", "runs"):
        operate(args.home, args.command, args.target)
    elif args.command == "key":
        print(json.loads((args.home / "private.json").read_text(encoding="utf-8"))["HERMES_ACCESS_TOKEN"])
    elif args.command == "status":
        running = launchctl("print", f"gui/{os.getuid()}/{LABEL}") == 0
        print("Hermes is running." if running else "Hermes is stopped.")
    else:
        launchctl("disable", f"gui/{os.getuid()}/{LABEL}")
        launchctl("bootout", f"gui/{os.getuid()}/{LABEL}")
        print("Hermes is stopped. Run `python3 -m hermes.connect` to start it again.")


if __name__ == "__main__":
    main()
