"""The ontology file: which kinds of things a project's knowledge graph holds, how they may be linked, and where to read them.

See docs/knowledge-graph.md. A file can only name files inside the repository. It cannot run commands.
"""

from __future__ import annotations

import json
import re
from dataclasses import dataclass
from pathlib import Path, PurePosixPath
from typing import Any

ONTOLOGY_FILE = "knowledge/ontology.json"
PACKS = Path(__file__).parent / "graph_packs"
DEFAULT_PACK = "code"
READERS = ("json", "text", "files", "python", "commits")
ANY_KIND = "Thing"
FIELD = re.compile(r"\{([\w.]+)\}")

_TOP = {"name", "include", "kinds", "links", "sources"}
_KIND = {"about", "is_a", "mention", "short_ids", "paths", "hub", "claim"}
_LINK = {"about", "from", "to", "reverse", "affects", "proof", "retires"}
_SOURCE = {"read", "files", "find", "local", "sort", "skip_listed_in", "limit", "make"}
_THING_RULE = {"thing", "id", "title", "keep", "each", "match"}
_LINK_RULE = {"link", "from", "to", "each", "match", "mentions_in", "optional"}


class OntologyError(ValueError):
    """The ontology file has a mistake, or there is nothing here to read."""


def as_list(value: Any) -> list[Any]:
    return value if isinstance(value, list) else [] if value is None else [value]


def is_private(path: str) -> bool:
    """Git's own folder and environment files can hold passwords, so they are never read."""
    parts = PurePosixPath(path).parts
    return ".git" in parts or any(part.startswith(".env") for part in parts)


@dataclass(frozen=True)
class Ontology:
    name: str
    kinds: dict[str, dict[str, Any]]
    links: dict[str, dict[str, Any]]
    sources: list[dict[str, Any]]

    def lineage(self, kind: str) -> list[str]:
        """The kind, then everything it is a kind of."""
        found = [kind]
        while (parent := self.kinds[found[-1]].get("is_a")) and parent not in found:
            found.append(parent)
        return found

    def is_a(self, kind: str, wanted: str) -> bool:
        return wanted == ANY_KIND or wanted in self.lineage(kind)

    def prefix(self, kind: str) -> str:
        """Kinds with a common origin share their names: a Document is also a File, so both are `file:<path>`."""
        return self.lineage(kind)[-1].lower().replace(" ", "-")

    def kind_named(self, text: str) -> str | None:
        return next((k for k in self.kinds if k == text), None) or next((k for k in self.kinds if k.lower() == text.lower()), None)

    def trait(self, kind: str, name: str) -> Any:
        return next((self.kinds[k][name] for k in self.lineage(kind) if name in self.kinds[k]), None)


def _read(path: Path) -> dict[str, Any]:
    try:
        data = json.loads(path.read_text(encoding="utf-8"))
    except (ValueError, RecursionError) as exc:
        raise OntologyError(f"{path.name} is not valid JSON: {exc}") from None
    except OSError as exc:
        raise OntologyError(f"{path.name} could not be read: {exc.strerror}") from None
    if not isinstance(data, dict):
        raise OntologyError(f"{path.name} must hold one JSON object")
    return data


def load_ontology(repo: Path | str, file: Path | str | None = None) -> Ontology:
    """Read the project's ontology with the packs it includes. A project without one gets the `code` pack."""
    path = Path(file) if file else Path(repo) / ONTOLOGY_FILE
    own = _read(path) if file or path.exists() else {"include": [DEFAULT_PACK]}
    merged: dict[str, Any] = {"kinds": {}, "links": {}, "sources": []}
    packs, done = {p.stem: p for p in PACKS.glob("*.json")}, set()

    def merge(data: dict[str, Any], *, is_own: bool) -> None:
        for name in as_list(data.get("include")):
            if name not in packs:
                raise OntologyError(f"include: there is no pack named {name}; choose from {', '.join(sorted(packs))}")
            if name not in done:
                done.add(name)
                merge(_read(packs[name]), is_own=False)
        for part, shape in (("kinds", dict), ("links", dict), ("sources", list)):
            if not isinstance(data.get(part, shape()), shape) or not all(isinstance(x, dict) for x in (
                    data.get(part, {}).values() if shape is dict else data.get(part, []))):
                raise OntologyError(f"{part} must be {'an object of objects' if shape is dict else 'a list of objects'}")
        merged["kinds"].update(data.get("kinds", {}))
        merged["links"].update(data.get("links", {}))
        merged["sources"] += [{**s, "own": is_own, "label": f"source {i} ({s.get('read')})"} for i, s in enumerate(data.get("sources", []), 1)]

    if set(own) - _TOP:
        raise OntologyError(f"unknown setting: {', '.join(sorted(set(own) - _TOP))}")
    merge(own, is_own=True)
    ontology = Ontology(str(own.get("name") or Path(repo).resolve().name), **merged)
    problems = _check_kinds(ontology.kinds) or _check_links(ontology) + [p for s in ontology.sources for p in _check_source(ontology, s)]
    if problems:
        raise OntologyError("\n".join(problems))
    return ontology


def _unknown(where: str, item: dict[str, Any], allowed: set[str]) -> list[str]:
    return [f"{where}: unknown setting {key}" for key in sorted(set(item) - allowed)]


def _bad_pattern(pattern: Any) -> str:
    try:
        re.compile(pattern)
    except (re.error, TypeError) as exc:
        return str(exc)
    return ""


def _check_kinds(kinds: dict[str, dict[str, Any]]) -> list[str]:
    found = []
    for name, kind in kinds.items():
        found += _unknown(name, kind, _KIND)
        if not re.fullmatch(r"[A-Z][\w -]*", name) or name == ANY_KIND:
            found.append(f"{name}: a kind starts with a capital and uses letters, digits, spaces and dashes; {ANY_KIND} is taken")
        if not kind.get("about"):
            found.append(f"{name}: about is missing; say in one sentence what it is")
        if "mention" in kind and (why := _bad_pattern(kind["mention"])):
            found.append(f"{name}: mention is not a valid pattern: {why}")
        seen, parent = {name}, kind.get("is_a")
        while parent:
            if parent not in kinds or parent in seen:
                found.append(f"{name}: is_a {'goes in a loop' if parent in seen else f'names an unknown kind: {parent}'}")
                break
            seen.add(parent)
            parent = kinds[parent].get("is_a")
    return found


def _check_links(ontology: Ontology) -> list[str]:
    found = []
    for name, link in ontology.links.items():
        found += _unknown(name, link, _LINK)
        found += [f"{name}: {key} is missing" for key in ("about", "from", "to", "reverse") if not link.get(key)]
        found += [f"{name}: {key} must be from or to" for key in ("affects", "proof") if link.get(key, "to") not in ("from", "to")]
        found += [f"{name}: {end} names an unknown kind: {kind}" for end in ("from", "to") for kind in as_list(link.get(end))
                  if kind != ANY_KIND and kind not in ontology.kinds]
    return found


def _check_source(ontology: Ontology, source: dict[str, Any]) -> list[str]:
    where = source["label"]
    found = _unknown(where, source, _SOURCE | {"own", "label"})
    if source.get("read") not in READERS:
        found.append(f"{where}: read must be one of {', '.join(READERS)}, not {source.get('read')}")
    files = as_list(source.get("files"))
    if not files and source.get("read") != "commits":
        found.append(f"{where}: files is missing")
    for pattern in files:
        if not isinstance(pattern, str) or pattern.startswith(("/", "~")) or ".." in PurePosixPath(pattern).parts:
            found.append(f"{where}: {pattern} points outside the project")
        elif is_private(pattern):
            found.append(f"{where}: {pattern} is private and is never read")
    if not isinstance(source.get("limit", 1), int) or source.get("limit", 1) < 1:
        found.append(f"{where}: limit must be a whole number above 0")
    if "find" in source:
        if why := _bad_pattern(source["find"]):
            found.append(f"{where}: find is not a valid pattern: {why}")
        elif source.get("read") != "text" or not re.compile(source["find"]).groupindex:
            found.append(f"{where}: find needs a named part, such as (?P<name>...), and only works with read: text")
    rules = source.get("make")
    if not isinstance(rules, list) or not rules or not all(isinstance(r, dict) for r in rules):
        return [*found, f"{where}: make must be a list of rules"]
    for number, rule in enumerate(rules, 1):
        found += _check_rule(ontology, f"{where}, rule {number}", rule)
    return found


def _check_rule(ontology: Ontology, where: str, rule: dict[str, Any]) -> list[str]:
    if ("thing" in rule) == ("link" in rule):
        return [f"{where}: needs either thing or link"]
    match = rule.get("match", {})
    if not isinstance(match, dict):
        return [f"{where}: match must be an object of field and pattern"]
    found = [f"{where}: match on {field} is not a valid pattern: {why}" for field, pattern in match.items() if (why := _bad_pattern(pattern))]
    known = lambda kind: isinstance(kind, str) and (kind in ontology.kinds or FIELD.search(kind))  # noqa: E731
    if "thing" in rule:
        found += _unknown(where, rule, _THING_RULE)
        found += [] if known(rule["thing"]) else [f"{where}: unknown kind: {rule['thing']}"]
        return found + ([] if isinstance(rule.get("id"), str) and rule["id"] else [f"{where}: id is missing"])
    found += _unknown(where, rule, _LINK_RULE)
    found += [] if rule["link"] in ontology.links else [f"{where}: unknown link: {rule['link']}"]
    for end in ("from", "to"):
        if end == "to" and "mentions_in" in rule:
            found += [f"{where}: unknown kind: {k}" for k in as_list(rule.get("to")) if k not in ontology.kinds]
            found += [f"{where}: {k} has no mention pattern" for k in as_list(rule.get("to")) if k in ontology.kinds and not ontology.trait(k, "mention")]
        elif not isinstance(rule.get(end), str) or ":" not in rule[end]:
            found.append(f"{where}: {end} must look like Kind:name")
        elif rule[end].split(":", 1)[0] not in ontology.kinds:
            found.append(f"{where}: unknown kind: {rule[end].split(':', 1)[0]}")
    return found
