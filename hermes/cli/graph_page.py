"""The knowledge graph as one page that works offline. It holds its own data, loads nothing and sends nothing."""

from __future__ import annotations

import html
import json
from pathlib import Path

from hermes.kernel.graph import Graph

TEMPLATE = Path(__file__).with_suffix(".html")


def render_page(graph: Graph) -> str:
    # Inside a script element only "<" can end it, so text from the project cannot break out of the data.
    data = json.dumps(graph.to_dict(), ensure_ascii=False, separators=(",", ":")).replace("<", "\\u003c")
    before, after = TEMPLATE.read_text(encoding="utf-8").split("__GRAPH__")
    return before.replace("__NAME__", html.escape(graph.ontology.name)) + data + after


def write_page(graph: Graph, root: Path, out: str | None = None) -> Path:
    """By default the page goes in `.hermes/`, which Git is told to ignore: the graph may hold more than the owner wants to share."""
    if out:
        path = Path(out).expanduser().resolve()
    else:
        folder = root / ".hermes"
        path, ignore = folder / "graph.html", folder / ".gitignore"
        if any(p.is_symlink() for p in (folder, path, ignore)):
            raise ValueError(f"{path} goes through a link, so it was not written. Use --out to choose a place.")
        folder.mkdir(exist_ok=True)
        if not ignore.exists():
            ignore.write_text("*\n", encoding="utf-8")
    path.write_text(render_page(graph), encoding="utf-8")
    return path
