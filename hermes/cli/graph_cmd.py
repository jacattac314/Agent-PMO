"""`hermes graph` — ask a project's knowledge graph a question, or write it as a page. See docs/knowledge-graph.md."""

from __future__ import annotations

import json
import subprocess
from collections import Counter
from pathlib import Path
from typing import Any

from hermes.cli.graph_page import write_page
from hermes.kernel.graph import Graph, build_graph
from hermes.kernel.graph_schema import load_ontology
from hermes.kernel.graph_sources import repository_root

QUESTIONS = {"summary": 0, "show": 1, "impact": 1, "why": 1, "path": 2}
DEPTH = {"impact": 2, "why": 8}
LIMIT = 25


def open_graph(repo: str | Path, ontology_file: str | None = None) -> Graph:
    root = repository_root(Path(repo).expanduser())
    return build_graph(root, load_ontology(root, Path(ontology_file).expanduser() if ontology_file else None))


def _name(graph: Graph, thing: str) -> str:
    about = graph.things[thing]
    return about["name"][:10] if graph.ontology.trait(about["kind"], "short_ids") else about["name"]


def _label(graph: Graph, thing: str) -> str:
    about = graph.things[thing]
    titled = _name(graph, thing) if about["title"] == about["name"] else f"{_name(graph, thing)}: {about['title']}"
    return titled + (" (replaced)" if about["retired"] else "")


def _word(graph: Graph, link: dict[str, Any], thing: str) -> str:
    return link["link"] if link["from"] == thing else graph.ontology.links[link["link"]]["reverse"]


def _source(graph: Graph, link: dict[str, Any]) -> str:
    """Where the link was read, unless that is one of the two things it links."""
    names = [graph.things[link[end]]["name"] for end in ("from", "to")]
    where = [w for w in link["where"] if w not in names and w not in [f"commit {name[:12]}" for name in names]]
    return f"  [{where[0]}]" if len(where) == len(link["where"]) else ""


def _capped(lines: list[str], indent: str = "") -> list[str]:
    return lines if len(lines) <= LIMIT else [*lines[:LIMIT], f"{indent}and {len(lines) - LIMIT} more (--json lists all)"]


def _summary(graph: Graph) -> list[str]:
    kinds = Counter(t["kind"] for t in graph.things.values())
    lines = [f"{graph.ontology.name}: {len(graph.things)} things, {len(graph.links)} links", "  " + ", ".join(f"{k} {n}" for k, n in kinds.most_common())]
    if graph.left_out:
        lines += ["Left out:", *_capped([f"  {x['what']}: {x['why']}  [{x['where']}]" for x in graph.left_out], "  ")]
    if graph.unused:
        lines += ["Rules in the setup file that never fit anything:", *(f"  {rule}" for rule in graph.unused)]
    return lines + [f"Note: {note}" for note in graph.notes]


def _show(graph: Graph, thing: str) -> list[str]:
    about = graph.things[thing]
    lines = [f"{_label(graph, thing)}  ({about['kind']})", *([f"  {about['doubt']}"] if about["doubt"] else []), *(f"  {key}: {value}" for key, value in about["props"].items())]
    groups: dict[str, list[str]] = {}
    for near in graph.around(thing):
        ends = {"from": thing, "to": near["id"], "where": near["where"]}
        groups.setdefault(near["link"], []).append(f"  {_label(graph, near['id'])}{_source(graph, ends)}")
    return lines + [line for word, rows in groups.items() for line in (word, *_capped(rows, "  "))]


def _tree(graph: Graph, found: list[dict[str, Any]], root: str) -> list[str]:
    under: dict[str, list[dict[str, Any]]] = {}
    for step in found:
        under.setdefault(step["because"], []).append(step)
    lines, stack = [], [(step, 1) for step in reversed(under.get(root, []))]
    while stack:
        step, level = stack.pop()
        doubt = f"  ({step['doubt']})" if step["doubt"] else ""
        lines.append(f"{'  ' * level}{_label(graph, step['id'])}  ({_word(graph, step, step['id'])}){doubt}{_source(graph, step)}")
        stack += [(child, level + 1) for child in reversed(under.get(step["id"], []))]
    return _capped(lines, "  ")


def _path(graph: Graph, steps: list[dict[str, Any]], start: str) -> list[str]:
    lines, at = [_label(graph, start)], start
    for step in steps:
        word, at = _word(graph, step, at), step["to"] if step["from"] == at else step["from"]
        lines.append(f"  {word} {_label(graph, at)}{_source(graph, step)}")
    return lines


def ask(graph: Graph, question: str, thing: str = "", other: str = "", depth: int | None = None) -> tuple[str, Any]:
    """The answer as text and as data. An unclear or missing name raises LookupError; a question asked wrongly raises ValueError."""
    if question not in QUESTIONS:
        raise ValueError(f"ask one of: {', '.join(QUESTIONS)}")
    if len([name for name in (thing, other) if name]) != QUESTIONS[question]:
        raise ValueError(f"{question} needs {('nothing else', 'one thing', 'two things')[QUESTIONS[question]]}")
    if question == "summary":
        counts = Counter(t["kind"] for t in graph.things.values())
        return "\n".join(_summary(graph)), {"name": graph.ontology.name, "things": len(graph.things), "links": len(graph.links), "kinds": dict(counts),
                                            "left_out": graph.left_out, "unused": graph.unused, "notes": graph.notes}
    start = graph.find(thing)
    if question == "show":
        return "\n".join(_show(graph, start)), {"id": start, **graph.things[start], "links": graph.around(start)}
    if question == "path":
        end = graph.find(other)
        steps = graph.path(start, end)
        return "\n".join(_path(graph, steps, start)) if steps else f"{_name(graph, start)} and {_name(graph, end)} are not connected.", steps
    depth, follow = depth or DEPTH[question], graph.impact if question == "impact" else graph.why
    found = follow(start, depth)
    if not found:
        return f"Nothing here depends on {_name(graph, start)}." if question == "impact" else f"No proof of {_name(graph, start)} in the graph.", found
    first = f"If {_label(graph, start)} changes, check:" if question == "impact" else f"Why believe {_label(graph, start)}:"
    lines = [first, *_tree(graph, found, start)]
    if len(follow(start, depth + 1)) > len(found):
        lines.append(f"There is more beyond {depth} steps.")
    return "\n".join(lines), found


def run_graph_command(*, question: str = "summary", thing: str = "", other: str = "", repo: str = ".", ontology_file: str | None = None,
                      depth: int | None = None, out: str | None = None, as_json: bool = False) -> int:
    try:
        graph = open_graph(repo, ontology_file)
        if question == "page":
            path = write_page(graph, repository_root(Path(repo).expanduser()), out)
            text, data = f"Wrote {path}. Open it in a browser.", {"page": str(path)}
        else:
            text, data = ask(graph, question, thing, other, depth)
    except (ValueError, LookupError, OSError, subprocess.SubprocessError) as exc:
        print(json.dumps({"error": str(exc)}, indent=2) if as_json else f"Error: {exc}")
        return 1
    print(json.dumps(data, indent=2, ensure_ascii=False) if as_json else text)
    return 0
