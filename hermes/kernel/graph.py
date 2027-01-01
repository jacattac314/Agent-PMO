"""A project's knowledge graph, read from its own files and Git history each time. See docs/knowledge-graph.md.

Links come only from exact references, and each one keeps the place it was read from. What could not be linked is in `left_out`.
"""

from __future__ import annotations

import posixpath
import re
from bisect import bisect_left
from collections import deque
from collections.abc import Iterator
from pathlib import Path
from typing import Any

from hermes.kernel.graph_schema import FIELD, Ontology, as_list
from hermes.kernel.graph_sources import HIDDEN, Reader, clean, repository_root


def _field(record: Any, name: str) -> Any:
    for part in name.split("."):
        record = record.get(part) if isinstance(record, dict) else None
    return record


def _text(value: Any) -> str:
    return ", ".join(_text(v) for v in value) if isinstance(value, list) else "" if value is None else str(value)


def _fill(template: str, record: dict[str, Any]) -> str | None:
    """None if a field is missing, because half a name would point at the wrong thing."""
    values = {name: _text(_field(record, name)) for name in FIELD.findall(template)}
    return FIELD.sub(lambda m: values[m[1]], template) if all(values.values()) else None


def _cases(rule: dict[str, Any], record: dict[str, Any]) -> Iterator[dict[str, Any]]:
    """The record once, or once for each item in the list that `each` names, if it matches."""
    for case in [{**record, "item": i} for i in as_list(_field(record, rule["each"]))] if "each" in rule else [record]:
        named: dict[str, Any] = {}
        for field, pattern in rule.get("match", {}).items():
            found = re.search(pattern, _text(_field(case, field)))
            if not found:
                break
            named |= found.groupdict()
        else:
            yield {**case, **named}


class Graph:
    def __init__(self, ontology: Ontology) -> None:
        self.ontology = ontology
        self.things: dict[str, dict[str, Any]] = {}
        self.links: list[dict[str, Any]] = []
        self.left_out: list[dict[str, str]] = []
        self.unused: list[str] = []
        self.notes: list[str] = []
        self._at: dict[str, list[dict[str, Any]]] = {}
        self._keys: dict[tuple[str, str, str], dict[str, Any]] = {}
        self._short: list[str] = []
        self._hidden: dict[str, str] = {}
        self._lost_proof: set[str] = set()

    # Building

    def _report(self, what: str, why: str, where: str) -> None:
        if (item := {"what": clean(what), "why": clean(why), "where": clean(where)}) not in self.left_out:
            self.left_out.append(item)

    def _clean_name(self, name: str) -> str:
        """Two different hidden names stay different, or the graph would show links that do not exist. A count gives no clue to the name."""
        safe = clean(name)
        return safe if safe == name else self._hidden.setdefault(name, f"{safe if HIDDEN in safe else HIDDEN}-{len(self._hidden) + 1}")

    def _add_thing(self, rule: dict[str, Any], case: dict[str, Any]) -> bool:
        kind, name = _fill(rule["thing"], case), _fill(rule["id"], case)
        if not kind or not name:
            return False
        if not (known := self.ontology.kind_named(kind)):
            self._report(name, f"unknown kind: {kind}", case["_where"])
            return True
        name = self._clean_name(name)
        thing = self.things.setdefault(f"{self.ontology.prefix(known)}:{name}", {"kind": known, "name": name, "title": name, "props": {}, "retired": False, "doubt": "", "where": clean(case["_where"])})
        if not self.ontology.is_a(thing["kind"], known):
            thing["kind"] = known
        if title := _fill(rule.get("title", ""), case):
            thing["title"] = clean(title)
        thing["props"] |= {f.rsplit(".", 1)[-1]: clean(_text(v)) for f in rule.get("keep", []) if (v := _field(case, f)) not in (None, "", [])}
        return True

    def _resolve(self, kind: str, name: str) -> str | None:
        prefix = self.ontology.prefix(kind)
        full = f"{prefix}:{self._clean_name(name)}"
        if full in self.things:
            return full
        if self.ontology.trait(kind, "short_ids") and len(name) >= 7:
            at = bisect_left(self._short, full)
            close = [i for i in self._short[at:at + 2] if i.startswith(full)]
            return close[0] if len(close) == 1 else None
        return None

    def _add_link(self, rule: dict[str, Any], case: dict[str, Any], start: str, end: str) -> None:
        spec = self.ontology.links[rule["link"]]
        for side, thing in (("from", start), ("to", end)):
            kind = self.things[thing]["kind"]
            if not any(self.ontology.is_a(kind, wanted) for wanted in as_list(spec[side])):
                return self._report(f"{start} -> {end}", f"{rule['link']} cannot go {side} {kind}", case["_where"])
        if start == end:
            return None
        key = (rule["link"], start, end)
        if key not in self._keys:
            self._keys[key] = link = {"link": rule["link"], "from": start, "to": end, "where": []}
            self.links.append(link)
            self._at.setdefault(start, []).append(link)
            self._at.setdefault(end, []).append(link)
            if spec.get("retires"):
                self.things[end]["retired"] = True
        if (where := clean(case["_where"])) not in self._keys[key]["where"]:
            self._keys[key]["where"].append(where)
        return None

    def _apply_link(self, rule: dict[str, Any], case: dict[str, Any]) -> bool:
        ends = []
        for side in ("from",) if "mentions_in" in rule else ("from", "to"):
            kind, template = rule[side].split(":", 1)
            if not (name := _fill(template, case)):
                return False
            if not (found := self._resolve(kind, name)):
                if not rule.get("optional"):
                    self._report(f"{rule['link']} -> {kind}:{name}", "leads nowhere: there is no such thing here", case["_where"])
                    if side == "to" and self.ontology.links[rule["link"]].get("proof") == "to":
                        self._lost_proof.add(ends[0])
                return True
            ends.append(found)
        targets = [ends[1]] if len(ends) == 2 else self._mentioned(rule, case, ends[0])
        for target in targets:
            self._add_link(rule, case, ends[0], target)
        return bool(targets)

    def _mentioned(self, rule: dict[str, Any], case: dict[str, Any], start: str) -> list[str]:
        text, found = " \n".join(_text(_field(case, f)) for f in as_list(rule["mentions_in"])), {}
        for kind in as_list(rule["to"]):
            folder = posixpath.dirname(self.things[start]["name"])
            for match in re.finditer(self.ontology.trait(kind, "mention"), text):
                name = (match[1] if match.re.groups else match[0]).rstrip(".")
                names = [posixpath.normpath(posixpath.join(folder, name)), name] if self.ontology.trait(kind, "paths") else [name]
                if name and (target := next((t for n in names if (t := self._resolve(kind, n))), None)):
                    found[target] = None
        return list(found)

    def _weigh_claims(self) -> None:
        """Mark what someone said and nothing in the graph backs up. Proof that is named but missing is not the same as no proof."""
        for thing, about in self.things.items():
            if self.ontology.trait(about["kind"], "claim"):
                proof = [(self.ontology.links[k["link"]].get("proof"), k) for k in self._at.get(thing, [])]
                if not any(end and k[end] != thing for end, k in proof):
                    about["doubt"] = "its proof is named but is not in this copy" if thing in self._lost_proof else "only a claim: nothing backs it up"

    # Asking

    def find(self, text: str) -> str:
        """The full id of the thing someone means. Never guesses: an unclear name raises LookupError with the choices."""
        text = text.strip()
        if text in self.things:
            return text
        name = text.removeprefix("#").lower()
        short = [i for i in self._short if len(name) >= 7 and name in (i[:len(name)], i.split(":", 1)[1][:len(name)])]
        tests = (lambda t: t["name"].lower() == name, lambda t: t["name"].lower().endswith(f"/{name}"),
                 lambda t: posixpath.basename(t["name"]).rsplit(".", 1)[0].lower() == name)
        for found in (*([i for i, t in self.things.items() if test(t)] for test in tests), short):
            if len(found) == 1:
                return found[0]
            if found:
                raise LookupError(f"{text} could be: {', '.join(sorted(found)[:10])}")
        near = sorted(i for i, t in self.things.items() if name and (name in i.lower() or name in t["title"].lower()))
        raise LookupError(f"nothing is called {text}" + (f"; did you mean: {', '.join(near[:10])}" if near else ""))

    def around(self, thing: str) -> list[dict[str, Any]]:
        """Everything one step away, with the link worded from this thing's side."""
        return [{"link": k["link"], "id": k["to"], "where": k["where"]} if k["from"] == thing else
                {"link": self.ontology.links[k["link"]]["reverse"], "id": k["from"], "where": k["where"]} for k in self._at.get(thing, [])]

    def _is_hub(self, thing: str) -> bool:
        return bool(self.ontology.trait(self.things[thing]["kind"], "hub"))

    def _follow(self, start: str, meaning: str, depth: int) -> list[dict[str, Any]]:
        seen, found, queue = {start}, [], deque([(start, 0)])
        while queue:
            at, steps = queue.popleft()
            for link in self._at.get(at, []) if steps < depth else []:
                end = self.ontology.links[link["link"]].get(meaning)
                if not end or link[end] in seen or self.things[link[end]]["retired"]:
                    continue
                seen.add(link[end])
                found.append({"id": link[end], "depth": steps + 1, "because": at, "doubt": self.things[link[end]]["doubt"], **link})
                queue.append((link[end], steps + 1))
        return found

    def impact(self, thing: str, depth: int = 2) -> list[dict[str, Any]]:
        """What may be wrong once this thing changes, nearest first."""
        return self._follow(thing, "affects", depth)

    def why(self, thing: str, depth: int = 8) -> list[dict[str, Any]]:
        """The proof behind this thing, then the proof behind that."""
        return self._follow(thing, "proof", depth)

    def path(self, start: str, end: str) -> list[dict[str, Any]]:
        """The shortest chain of links between two things. Through hubs or replaced things only if there is no other way."""
        for strict in (True, False):
            came: dict[str, tuple[str, dict[str, Any]] | None] = {start: None}
            queue = deque([start])
            while queue and end not in came:
                at = queue.popleft()
                for link in self._at.get(at, []):
                    other = link["to"] if link["from"] == at else link["from"]
                    if other in came or (strict and other != end and (self._is_hub(other) or self.things[other]["retired"])):
                        continue
                    came[other] = (at, link)
                    queue.append(other)
            if end in came:
                steps, at = [], end
                while (step := came[at]) is not None:
                    at = step[0]
                    steps.append(step[1])
                return steps[::-1]
        return []

    def to_dict(self) -> dict[str, Any]:
        o = self.ontology
        return {"name": o.name, "kinds": {k: {"about": v["about"], "is_a": v.get("is_a")} for k, v in o.kinds.items()}, "link_kinds": o.links,
                "things": self.things, "links": self.links, "left_out": self.left_out, "notes": self.notes}


def build_graph(repo: Path | str, ontology: Ontology) -> Graph:
    """Read every source. Things come first, so a link can point at something that another source describes."""
    graph = Graph(ontology)
    reader = Reader(repository_root(repo), graph._report)
    batches = [(source, reader.records(source)) for source in ontology.sources]
    graph.notes = list(dict.fromkeys(reader.notes))
    used: set[int] = set()
    for source, records in batches:
        for rule in source["make"]:
            if "thing" in rule:
                used |= {id(rule) for record in records for case in _cases(rule, record) if graph._add_thing(rule, case)}
    graph._short = sorted(i for i, t in graph.things.items() if ontology.trait(t["kind"], "short_ids"))
    for source, records in batches:
        for rule in source["make"]:
            if "link" in rule:
                used |= {id(rule) for record in records for case in _cases(rule, record) if graph._apply_link(rule, case)}
    graph._weigh_claims()
    for source, records in batches:
        if source["own"] and records:
            graph.unused += [f"{source['label']}, rule {n} ({r.get('thing') or r['link']})" for n, r in enumerate(source["make"], 1) if id(r) not in used]
        elif source["own"] and source["read"] != "commits":
            graph.unused.append(f"{source['label']}: no file matches {' or '.join(as_list(source['files']))}, or none has anything to read")
    return graph
