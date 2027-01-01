"""Reads what a knowledge graph is made from: files and Git history inside one repository. Nothing here writes or runs project code."""

from __future__ import annotations

import ast
import ipaddress
import json
import posixpath
import re
import secrets
import warnings
from collections.abc import Callable, Iterator
from pathlib import Path
from typing import Any

from hermes.kernel.graph_schema import OntologyError, as_list, is_private
from hermes.kernel.redaction import redact_text
from hermes.kernel.worktree import run_git

MAX_BYTES = 5_000_000
MAX_COMMITS = 5000
HIDDEN = "[hidden]"
_CONTACT = re.compile(r"[\w.+-]+@[\w-]+(?:\.[\w-]+)+")
_IP = re.compile(r"\b\d{1,3}(?:\.\d{1,3}){3}\b")
_TAILNET = ipaddress.ip_network("100.64.0.0/10")
_PULL = re.compile(r"^Merge pull request #(\d+)\b|\(#(\d+)\)$")


def _hide_ip(found: re.Match[str]) -> str:
    try:
        return HIDDEN if ipaddress.ip_address(found[0]) in _TAILNET else found[0]
    except ValueError:
        return found[0]


def clean(text: str) -> str:
    """Hide secrets, private paths, email addresses and tailnet addresses."""
    return _IP.sub(_hide_ip, _CONTACT.sub(HIDDEN, redact_text(text)))


def repository_root(folder: Path | str) -> Path:
    found = run_git(Path(folder), "rev-parse", "--show-toplevel") if Path(folder).is_dir() else None
    if found is None or found.returncode != 0:
        raise OntologyError(f"{Path(folder).name or folder} is not a Git repository")
    return Path(found.stdout.strip()).resolve()


def file_pattern(glob: str) -> re.Pattern[str]:
    """`*` stays inside one folder, `**` crosses folders, `?` is one character and `[0-9]` one of a set."""
    parts = {"**/": "(?:.*/)?", "**": ".*", "*": "[^/]*", "?": "[^/]"}
    one_of = re.compile(r"\[(!?)(.[^\]]*)\]")

    def translate(part: str) -> str:
        if found := one_of.fullmatch(part):
            members = re.sub(r"([\\\[&~|^])", r"\\\1", found[2])
            return f"[^/{members}]" if found[1] else f"[{members}]"
        return parts.get(part) or re.escape(part)

    return re.compile("".join(translate(p) for p in re.split(r"(\*\*/|\*\*|\*|\?|\[!?.[^\]]*\])", glob) if p))


class Reader:
    """Turns each source into records. Fields that start with an underscore come from here; all others come from the data."""

    def __init__(self, root: Path, report: Callable[[str, str, str], None]) -> None:
        self.root, self.report, self.notes = root, report, []
        listed = run_git(root, "ls-files", "-z", "--cached", "--others", "--exclude-standard").stdout.split("\0")
        self.known = sorted({name for name in listed if name})
        self._known_set = set(self.known)

    def records(self, source: dict[str, Any]) -> list[dict[str, Any]]:
        found = list(self._commits(source.get("limit", MAX_COMMITS)) if source["read"] == "commits" else self._files(source))
        if old := source.get("skip_listed_in"):
            replaced = {name for r in found for name in as_list(r.get(old))}
            found = [r for r in found if r["_name"] not in replaced]
        return sorted(found, key=lambda r: str(r.get(source["sort"], ""))) if source.get("sort") else found

    def _paths(self, source: dict[str, Any]) -> Iterator[tuple[str, Path]]:
        for glob in as_list(source["files"]):
            names = [p.relative_to(self.root).as_posix() for p in sorted(self.root.glob(glob))] if source.get("local") else self.known
            for name in names:
                path = self.root / name
                if file_pattern(glob).fullmatch(name) and not is_private(name) and path.is_file() and path.resolve().is_relative_to(self.root):
                    yield name, path

    def _files(self, source: dict[str, Any]) -> Iterator[dict[str, Any]]:
        for name, path in self._paths(source):
            about = {"_path": name, "_name": path.stem, "_where": name}
            if source["read"] == "files":
                yield about
            elif path.stat().st_size > MAX_BYTES:
                self.report(name, "the file is too large to read", name)
            else:
                text = path.read_text(encoding="utf-8", errors="replace")
                yield from self._found(source["find"], text, about) if "find" in source else getattr(self, f"_{source['read']}")(name, text, about)

    @staticmethod
    def _found(pattern: str, text: str, about: dict[str, Any]) -> Iterator[dict[str, Any]]:
        """One record for each place the pattern fits, with its named parts as fields."""
        for match in re.finditer(pattern, text, re.M):
            yield {**match.groupdict(), **about, "_where": f"{about['_path']}:{text.count(chr(10), 0, match.start()) + 1}"}

    def _text(self, _name: str, text: str, about: dict[str, Any]) -> Iterator[dict[str, Any]]:
        heading = re.search(r"^#+ +(.+)", text, re.M)
        yield {**about, "_text": text, "_title": heading[1].replace("`", "").strip() if heading else None}

    def _json(self, name: str, text: str, about: dict[str, Any]) -> Iterator[dict[str, Any]]:
        lines = name.endswith(".jsonl")
        for number, part in enumerate(text.splitlines() if lines else [text], 1):
            where = f"{name}:{number}" if lines else name
            try:
                data = json.loads(part) if part.strip() else []
            except (ValueError, RecursionError):
                self.report(name, "not valid JSON", where)
                continue
            for record in data if isinstance(data, list) else [data]:
                if isinstance(record, dict):
                    yield {**record, **about, "_where": where}
                else:
                    self.report(name, "not a JSON object", where)

    def _python(self, name: str, text: str, about: dict[str, Any]) -> Iterator[dict[str, Any]]:
        try:
            with warnings.catch_warnings():
                warnings.simplefilter("ignore")
                tree = ast.parse(text)
        except (SyntaxError, ValueError, RecursionError, MemoryError):
            self.report(name, "not valid Python", name)
            return
        folder, found = posixpath.dirname(name), {}
        roots = [folder]
        while roots[-1]:
            roots.append(posixpath.dirname(roots[-1]))
        for node in ast.walk(tree):
            if isinstance(node, ast.Import):
                wanted = [(roots + ["src"], [alias.name]) for alias in node.names]
            elif isinstance(node, ast.ImportFrom):
                # `from a import b` means the file a/b.py if there is one, and a itself if not.
                base = node.module or ""
                places = roots[node.level - 1:node.level] if node.level else roots + ["src"]
                wanted = [(places, [f"{base}.{alias.name}".strip("."), base]) for alias in node.names]
            else:
                continue
            for places, modules in wanted:
                if file := next((f for module in modules for place in places for f in self._module_files(place, module) if f in self._known_set), None):
                    found[file] = None
        yield {**about, "_imports": list(found)}

    @staticmethod
    def _module_files(place: str, module: str) -> tuple[str, str]:
        path = posixpath.join(place, *filter(None, module.split(".")))
        return f"{path}.py", posixpath.join(path, "__init__.py")

    def _commits(self, limit: int) -> Iterator[dict[str, Any]]:
        if run_git(self.root, "rev-parse", "--is-shallow-repository").stdout.strip() == "true":
            self.notes.append("This copy has only part of its Git history, so links to older commits are missing. `git fetch --unshallow` gets the rest.")
        mark = secrets.token_hex(8)  # a commit message cannot contain it, so it cannot pass for something else
        log = run_git(self.root, "log", "-z", "--name-only", "--topo-order", "--no-show-signature", f"--max-count={limit + 1}",
                      f"--format={mark}c" + f"{mark}f".join(("%H", "%P", "%cI", "%s", "%b", "")), timeout=120)
        blocks = log.stdout.split(f"{mark}c")[1:]
        if len(blocks) > limit:
            self.notes.append(f"Only the newest {limit} commits were read. Set `limit` in the ontology file to read more.")
        commits: dict[str, dict[str, Any]] = {}
        for block in blocks[:limit]:
            sha, parents, date, subject, body, names = block.split(f"{mark}f")
            commits[sha] = {"sha": sha, "parents": parents.split(), "date": date, "subject": subject, "_name": sha, "_where": f"commit {sha[:12]}",
                            "files": [n for n in names.replace("\n", "\0").split("\0") if n]}
            if number := _PULL.search(subject):
                first_line = body.strip().split("\n")[0]
                commits[sha] |= {"pull_request": number[1] or number[2], "pull_title": first_line if number[1] else subject[:number.start()].strip()}
        for commit in reversed(list(commits.values())):  # oldest first, so a commit belongs to the first pull request that merged it
            if "pull_request" in commit and len(commit["parents"]) == 2:
                for inner in self._before(commits, commit["parents"][1]) - self._before(commits, commit["parents"][0]):
                    commits[inner].setdefault("pull_request", commit["pull_request"])
        yield from commits.values()

    @staticmethod
    def _before(commits: dict[str, dict[str, Any]], sha: str) -> set[str]:
        seen, queue = set(), [sha]
        while queue:
            if (at := queue.pop()) in commits and at not in seen:
                seen.add(at)
                queue += commits[at]["parents"]
        return seen
