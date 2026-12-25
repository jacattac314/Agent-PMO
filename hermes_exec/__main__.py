"""Command line: setup, serve, enroll, token, audit."""
from __future__ import annotations

import argparse
import getpass
import json
import os
import subprocess
import sys
from pathlib import Path

from .app import create_app, new_enroll_code
from .commands import Config
from .store import Store

HOME = Path(os.environ.get("HERMES_EXEC_HOME", "~/.hermes-exec")).expanduser()
PORT, HTTPS_PORT = 8770, 8444


def tailnet_host() -> str:
    for exe in ("tailscale", "/Applications/Tailscale.app/Contents/MacOS/Tailscale"):
        try:
            out = subprocess.run([exe, "status", "--json"], capture_output=True, text=True, timeout=10, check=True).stdout
            return json.loads(out)["Self"]["DNSName"].rstrip(".").lower()
        except (OSError, subprocess.SubprocessError, ValueError, KeyError):
            continue
    sys.exit("Could not read this computer's Tailscale name. Pass it with --host.")


def main() -> None:
    parser = argparse.ArgumentParser(prog="hermes_exec", description=__doc__)
    sub = parser.add_subparsers(dest="cmd", required=True)
    setup = sub.add_parser("setup", help="write the config file")
    setup.add_argument("--project", action="append", required=True, metavar="FOLDER", help="repeat for more projects")
    setup.add_argument("--host", help="this computer's Tailscale name (default: ask Tailscale)")
    setup.add_argument("--device", default="Mac Studio")
    for name, text in (("serve", "run the service"), ("enroll", "print a one-time code to add a phone"),
                       ("token", "replace the Shortcut token and print it"), ("audit", "print and check the audit log")):
        sub.add_parser(name, help=text)
    args = parser.parse_args()
    config_file = HOME / "config.json"

    if args.cmd == "setup":
        host = args.host or tailnet_host()
        folders = [Path(p).expanduser().resolve() for p in args.project]
        if missing := [str(f) for f in folders if not f.is_dir()]:
            sys.exit(f"Not a folder: {', '.join(missing)}")
        HOME.mkdir(parents=True, exist_ok=True, mode=0o700)
        config_file.write_text(json.dumps({
            "device": args.device, "user": getpass.getuser(), "rp_id": host, "origin": f"https://{host}:{HTTPS_PORT}",
            "projects": {f.name: str(f) for f in folders},
        }, indent=2) + "\n", encoding="utf-8")
        Config.load(config_file)
        print(f"Wrote {config_file}\n\nNext:\n  tailscale serve --bg --https={HTTPS_PORT} http://127.0.0.1:{PORT}\n"
              f"  {sys.executable} -m hermes_exec serve\n\nThen open https://{host}:{HTTPS_PORT} on your iPhone.")
        return

    if not config_file.exists():
        sys.exit("Run setup first.")
    store = Store(HOME / "state.sqlite")
    if args.cmd == "serve":
        import uvicorn

        app = create_app(Config.load(config_file), store)
        if not store.all("SELECT 1 FROM passkeys"):
            print(f"\n  No phone added yet. One-time code (10 minutes): {new_enroll_code(store)}\n", flush=True)
        uvicorn.run(app, host="127.0.0.1", port=PORT, access_log=False)
    elif args.cmd == "enroll":
        print(new_enroll_code(store))
    elif args.cmd == "token":
        store.revoke("token")
        print(store.issue("token", 365 * 86400))
    elif args.cmd == "audit":
        for r in store.all("SELECT * FROM audit ORDER BY seq"):
            print(f"{r['seq']:>5}  {r['ts']:.3f}  {r['event']:<16} {r['request_id']:<17} {r['detail']}")
        intact = store.audit_intact()
        print("Log chain intact." if intact else "LOG CHAIN BROKEN: a row was changed or removed.")
        sys.exit(0 if intact else 1)


if __name__ == "__main__":
    main()
