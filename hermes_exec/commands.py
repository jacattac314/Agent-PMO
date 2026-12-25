"""Turn a spoken phrase into one exact command, and command output into one spoken sentence.

No model is involved: a phrase either matches the configured list or it is refused. Only the project name may be
misheard, and only when there is a single project to choose. The approval then says so.
"""
from __future__ import annotations

import difflib
import hashlib
import json
import os
import re
import secrets
import shutil
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any

DEFAULT_PATH = "/usr/bin:/bin:/usr/sbin:/sbin:/usr/local/bin:/opt/homebrew/bin"

# fsmonitor is switched off because a repository's own config could use it to start another program.
GIT = ["git", "--no-optional-locks", "-c", "core.fsmonitor=false"]
DEFAULT_COMMANDS: dict[str, dict[str, Any]] = {
    # "get" is how dictation usually hears "git".
    "git status": {"phrases": ["git status", "get status", "status"], "argv": [*GIT, "status", "--short", "--branch"]},
    "last commit": {
        "phrases": ["last commit", "latest commit"],
        "argv": [*GIT, "log", "-1", "--no-show-signature", "--format=%s, %cr"],
    },
}

APP_DIRS = ["/Applications", "/System/Applications", "/System/Cryptexes/App/System/Applications"]
APP_NICKNAMES = {"vs code": "visual studio code", "vscode": "visual studio code", "system preferences": "system settings"}
# Their windows hold passwords, so they can be opened but are never shown.
PRIVATE_APPS = {"1password", "1password 7", "bitwarden", "dashlane", "keepassxc", "keychain access", "lastpass", "passwords", "proton pass"}


class Refused(Exception):
    """The request was not understood or is not allowed. The message is safe to speak."""


@dataclass(frozen=True)
class Config:
    device: str
    rp_id: str
    origin: str
    user: str
    projects: dict[str, str]
    commands: dict[str, dict[str, Any]] = field(default_factory=lambda: DEFAULT_COMMANDS)
    ttl_s: int = 120
    timeout_s: int = 60
    path: str = DEFAULT_PATH
    app_dirs: list[str] = field(default_factory=lambda: APP_DIRS)

    @classmethod
    def load(cls, file: Path) -> "Config":
        raw = json.loads(file.read_text(encoding="utf-8"))
        raw["commands"] = {**DEFAULT_COMMANDS, **raw.get("commands", {})}
        cfg = cls(**raw)
        cfg.phrase_table()  # fail at startup, not on the first request
        return cfg

    def phrase_table(self) -> dict[str, tuple[str, str]]:
        """Every accepted sentence, mapped to (command, project)."""
        table: dict[str, tuple[str, str]] = {}
        for name, spec in self.commands.items():
            if not spec.get("argv") or not all(isinstance(a, str) for a in spec["argv"]):
                raise ValueError(f"command '{name}' needs argv as a list of strings")
            for phrase in map(core, spec["phrases"]):
                for project in self.projects:
                    sentences = [f"{phrase} {word} {normalize(project)}" for word in ("on", "in", "for")]
                    if len(self.projects) == 1:
                        sentences.append(phrase)
                    for sentence in sentences:
                        if table.setdefault(sentence, (name, project)) != (name, project):
                            raise ValueError(f"'{sentence}' could mean two different commands")
        return table


def normalize(text: str) -> str:
    return " ".join(re.sub(r"[^a-z0-9]+", " ", text.lower()).split())


def core(text: str) -> str:
    """The phrase without filler, applied to speech and configured phrases alike."""
    return re.sub(r"^(please )?(run )?(a |the )?", "", normalize(text))


def match(cfg: Config, text: str) -> tuple[str, str, str]:
    """(command, project, note). The note is empty unless the project name was misheard."""
    said = core(text)
    found = cfg.phrase_table().get(said)
    if found:
        return (*found, "")
    phrase, _, heard = re.sub(r" (on|in|for) ", "\n", said, count=1).partition("\n")
    name = next((n for n, spec in cfg.commands.items() if phrase in map(core, spec["phrases"])), None)
    if not name:
        raise Refused(f"I don't have a command for \"{' '.join(text.split())[:80]}\". Nothing ran.")
    if len(cfg.projects) > 1:
        raise Refused(f"I heard {name}, but not which project. Add one of these: {', '.join(cfg.projects)}. Nothing ran.")
    [project] = cfg.projects
    wanted, got = normalize(project).split(), heard.split()
    # Extra words could be a second instruction, so they are refused rather than dropped.
    if len(got) > len(wanted) + 1 or got[: len(wanted)] == wanted:
        raise Refused(f"I heard more than a project name in \"{' '.join(text.split())[:80]}\". Nothing ran.")
    return name, project, f'Heard "{heard}". Using {project}, the only project set up.'


def installed_apps(cfg: Config) -> dict[str, tuple[str, str]]:
    """Spoken name -> (name, path), looking one folder deep for suites that have their own folder."""
    apps: dict[str, tuple[str, str]] = {}

    def look(folder: str, deeper: bool) -> None:
        try:
            entries = sorted(os.scandir(folder), key=lambda e: e.name)
        except OSError:
            return
        for entry in entries:
            if entry.name.endswith(".app"):
                apps.setdefault(normalize(entry.name[:-4]), (entry.name[:-4], entry.path))
            elif deeper and entry.is_dir():
                look(entry.path, False)

    for folder in cfg.app_dirs:
        look(folder, True)
    return apps


def find_app(cfg: Config, text: str) -> tuple[str, str] | None:
    """(name, path) of the one installed app that was asked for, or None if this isn't a request to open something."""
    asked = re.fullmatch(r"(?:open up|open|launch|pull up|bring up)(?: (.+))?", core(text))
    if not asked:
        return None
    wanted = re.sub(rf" on (?:my |the )?(?:mac|computer|{re.escape(normalize(cfg.device))})$", "", asked[1] or "")
    wanted = re.sub(r"^(?:the|my) | app$", "", wanted)
    wanted = APP_NICKNAMES.get(wanted, wanted)
    apps = installed_apps(cfg)
    if wanted in apps:
        return apps[wanted]
    names = [n for n in apps if wanted and f" {wanted} " in f" {n} "] or difflib.get_close_matches(wanted, apps, 3, 0.8)
    if len(names) == 1:
        return apps[names[0]]
    if names:
        raise Refused(f"Which one: {', '.join(apps[n][0] for n in names[:5])}? Nothing ran.")
    raise Refused(f"I can't find an app called \"{wanted[:60]}\" on {cfg.device}. Nothing ran.")


def file_sha256(path: str) -> str:
    with open(path, "rb") as f:
        return hashlib.file_digest(f, "sha256").hexdigest()


def build_envelope(cfg: Config, text: str, now: float) -> dict[str, Any]:
    """Everything the approval covers. Changing any field changes the digest that Face ID signs."""
    app = find_app(cfg, text) if core(text) not in cfg.phrase_table() else None
    if app:
        private = normalize(app[0]) in PRIVATE_APPS
        name, project, folder, argv = f"open {app[0]}", cfg.device, "~", ["open", "-a", app[1]]
        note = (f"Opens {app[0]}. Its window will not be shown here, because it can hold passwords." if private
                else f"Opens {app[0]} and shows its window here for a few seconds.")
    else:
        name, project, note = match(cfg, text)
        folder, argv, private = cfg.projects[project], list(cfg.commands[name]["argv"]), False
    exe = shutil.which(argv[0], path=cfg.path)
    if not exe:
        raise Refused(f"{argv[0]} is not installed on {cfg.device}. Nothing ran.")
    cwd = os.path.realpath(os.path.expanduser(folder))
    if not os.path.isdir(cwd):
        raise Refused(f"The {project} folder is missing on {cfg.device}. Nothing ran.")
    return {
        "v": 1,
        "id": secrets.token_hex(8),
        "nonce": secrets.token_hex(16),
        "user": cfg.user,
        "device": cfg.device,
        "project": project,
        "command": name,
        "note": note,
        "app": app[0] if app else "",
        "show": app[1] if app and not private else "",
        "argv": [exe, *argv[1:]],
        "exe_sha256": file_sha256(exe),
        "cwd": cwd,
        "env": {"PATH": cfg.path, "HOME": os.path.expanduser("~"), "LANG": "en_US.UTF-8", "LC_ALL": "C"},
        "timeout_s": int(cfg.commands.get(name, {}).get("timeout_s", cfg.timeout_s)),
        "created_at": int(now),
        "expires_at": int(now) + cfg.ttl_s,
    }


def canonical(envelope: dict[str, Any]) -> str:
    return json.dumps(envelope, sort_keys=True, separators=(",", ":"), ensure_ascii=True)


def digest(canonical_json: str) -> bytes:
    """The WebAuthn challenge. The approval page computes the same value from the text it displays."""
    return hashlib.sha256(b"hermes-exec-v1\n" + canonical_json.encode()).digest()


def _count(n: int, one: str, many: str) -> str:
    return f"{n} {one if n == 1 else many}"


def say(envelope: dict[str, Any], exit_code: int | None, output: str) -> str:
    """One sentence taken from the real output. A failure is never phrased as a success."""
    project, name = envelope["project"], envelope["command"]
    lines = [ln for ln in re.sub(r"\x1b\[[0-9;?]*[ -/]*[@-~]", "", output).splitlines() if ln.strip()]
    last = lines[-1].strip()[:200] if lines else "There was no output"
    if exit_code is None:
        return f"{name} on {project} was stopped after {envelope['timeout_s']} seconds. It did not finish."
    if exit_code != 0:
        return f"{name} on {project} failed with exit code {exit_code}. {last}."
    if envelope.get("app"):
        return f"Opened {envelope['app']} on {project}."
    if name == "git status" and lines and lines[0].startswith("## "):
        head = lines[0][3:]
        branch = re.sub(r"^(No commits yet on |Initial commit on )", "", head).split("...")[0].split(" [")[0]
        where = "is not on a branch" if head.startswith("HEAD (no branch)") else f"is on {branch}"
        sync = re.search(r"\[(.+)\]$", head)
        untracked = sum(ln.startswith("??") for ln in lines[1:])
        changed = len(lines) - 1 - untracked
        parts = [_count(changed, "changed file", "changed files")] if changed else []
        parts += [_count(untracked, "untracked file", "untracked files")] if untracked else []
        return f"{project} {where}{', ' + sync.group(1) if sync else ''}. {' and '.join(parts) or 'No changes'}."
    return f"{name} on {project}: {last}."
