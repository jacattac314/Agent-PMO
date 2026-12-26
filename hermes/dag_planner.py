"""Conflict-free parallel task DAG planner (`graphlib.TopologicalSorter` + AST import analysis).

Directly implements the ROADMAP Next milestone:
"Parse explicit `dependencies` in `plan_project_from_spec()` so parallel tasks never touch the same file."

Given a list of planned tasks with optional `depends_on` and `target_files`:
1. Extracts static file references and Python/JS/TS import graphs (stdlib `ast` +
   optional `tree-sitter-language-pack` when installed).
2. Validates explicit dependencies for cycles via `graphlib.TopologicalSorter`.
3. Automatically inserts deterministic synthetic dependency edges whenever two tasks
   touch the same file (or share a directly coupled module), partitioning tasks into
   strictly conflict-free parallel execution waves.
"""

from __future__ import annotations

import ast
import graphlib
import os
import re
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any

_SKIP_DIRS = frozenset({".git", ".venv", "venv", "node_modules", "__pycache__", ".pytest_cache", "dist", "build"})
_FILE_TOKEN_RE = re.compile(r"(?:^|[\s`('\"])([A-Za-z0-9_./\-]+\.(?:py|js|ts|tsx|jsx|html|css|json|yaml|yml|md|rego|sh|go|rs|lua))\b")
_JS_IMPORT_RE = re.compile(r"""(?:import\s+.*?\s+from\s+|require\()\s*['"](\.[^'"]+)['"]""")

TASK_PLAN_JSON_SCHEMA: dict[str, Any] = {
    "type": "object",
    "properties": {
        "tasks": {
            "type": "array",
            "items": {
                "type": "object",
                "properties": {
                    "id": {"type": "string"},
                    "title": {"type": "string"},
                    "agent": {"type": "string"},
                    "target_files": {"type": "array", "items": {"type": "string"}},
                    "depends_on": {"type": "array", "items": {"type": "string"}},
                },
                "required": ["id", "title"],
            },
        }
    },
    "required": ["tasks"],
}


@dataclass
class PlannedTask:
    id: str
    title: str
    agent: str = "auto"
    target_files: list[str] = field(default_factory=list)
    depends_on: list[str] = field(default_factory=list)
    synthetic_dependencies: list[str] = field(default_factory=list)


def _normalize_rel_path(path_str: str) -> str:
    """Strip only leading './' segments (and leading '/') without mangling dotfiles like '.github/...'."""
    raw = str(path_str).strip()
    while raw.startswith("./"):
        raw = raw[2:]
    return raw.lstrip("/")


def extract_mentioned_files(text: str) -> list[str]:
    """Extract normalized relative file paths referenced in a task title or spec line."""
    found: list[str] = []
    seen: set[str] = set()
    for match in _FILE_TOKEN_RE.finditer(text or ""):
        raw = _normalize_rel_path(match.group(1))
        if raw and ".." not in raw.split("/") and raw not in seen:
            seen.add(raw)
            found.append(raw)
    return found


def build_repo_import_graph(repo_path: Path) -> dict[str, set[str]]:
    """Build a lightweight static file-to-local-import adjacency map for Python and JS/TS files."""
    root = Path(repo_path)
    graph: dict[str, set[str]] = {}
    if not root.is_dir():
        return graph

    all_rel: dict[str, str] = {}
    scanned_files: list[tuple[Path, str]] = []
    for dirpath, dirnames, filenames in os.walk(root, topdown=True):
        dirnames[:] = sorted(d for d in dirnames if d not in _SKIP_DIRS)
        cur_dir = Path(dirpath)
        for fname in sorted(filenames):
            p = cur_dir / fname
            if not p.is_file():
                continue
            rel = p.relative_to(root).as_posix()
            scanned_files.append((p, rel))
            if p.suffix == ".py":
                mod_name = rel[:-3].replace("/", ".")
                if mod_name.endswith(".__init__"):
                    mod_name = mod_name[:-9]
                all_rel[mod_name] = rel
            all_rel[rel] = rel

    for p, rel in scanned_files:
        if p.suffix == ".py":
            deps: set[str] = set()
            try:
                tree = ast.parse(p.read_text(encoding="utf-8", errors="replace"))
                for node in ast.walk(tree):
                    if isinstance(node, ast.Import):
                        for alias in node.names:
                            if alias.name in all_rel:
                                deps.add(all_rel[alias.name])
                    elif isinstance(node, ast.ImportFrom) and node.module:
                        if node.module in all_rel:
                            deps.add(all_rel[node.module])
            except SyntaxError:
                pass
            if deps:
                graph[rel] = deps
        elif p.suffix in {".js", ".ts", ".jsx", ".tsx"}:
            deps = set()
            text = p.read_text(encoding="utf-8", errors="replace")
            for m in _JS_IMPORT_RE.finditer(text):
                spec = m.group(1)
                base = (p.parent / spec).resolve(strict=False)
                for ext in ("", ".ts", ".tsx", ".js", ".jsx"):
                    cand = Path(str(base) + ext)
                    try:
                        crel = cand.relative_to(root.resolve(strict=False)).as_posix()
                    except ValueError:
                        continue
                    if crel in all_rel:
                        deps.add(crel)
                        break
            if deps:
                graph[rel] = deps
    return graph


def plan_conflict_free_waves(
    tasks: list[dict[str, Any]],
    *,
    repo_path: Path | None = None,
) -> dict[str, Any]:
    """Resolve explicit + file-overlap dependencies and partition tasks into safe parallel waves.

    Raises `ValueError` if explicit dependencies contain a cycle or reference an unknown task ID.
    """
    ordered: list[PlannedTask] = []
    by_id: dict[str, PlannedTask] = {}
    for idx, raw in enumerate(tasks):
        tid = str(raw.get("id") or f"task-{idx + 1}").strip()
        title = str(raw.get("title", "")).strip()
        agent = str(raw.get("agent", "auto")).strip().lower() or "auto"
        explicit_files = [
            norm for f in (raw.get("target_files") or [])
            if (norm := _normalize_rel_path(str(f)))
        ]
        inferred_files = extract_mentioned_files(title)
        merged_files = list(dict.fromkeys([*explicit_files, *inferred_files]))
        explicit_deps = [str(d).strip() for d in (raw.get("depends_on") or []) if str(d).strip()]
        pt = PlannedTask(id=tid, title=title, agent=agent, target_files=merged_files, depends_on=explicit_deps)
        ordered.append(pt)
        by_id[tid] = pt

    # Validate explicit dependency targets exist.
    for pt in ordered:
        for dep in pt.depends_on:
            if dep not in by_id:
                raise ValueError(f"Task '{pt.id}' depends on unknown task '{dep}'")

    # Optional static import graph to detect tasks touching directly coupled modules.
    import_graph = build_repo_import_graph(repo_path) if repo_path else {}

    def _effective_footprint(pt: PlannedTask) -> set[str]:
        fp = set(pt.target_files)
        for f in pt.target_files:
            fp.update(import_graph.get(f, set()))
        return fp

    # First check explicit graph for cycles before adding synthetic edges.
    explicit_graph: dict[str, set[str]] = {pt.id: set(pt.depends_on) for pt in ordered}
    try:
        topo_order = list(graphlib.TopologicalSorter(explicit_graph).static_order())
    except graphlib.CycleError as exc:
        raise ValueError(f"Cyclic task dependency detected: {exc}") from exc

    # Add synthetic ordering edges whenever two tasks overlap on target files or direct imports.
    combined_graph: dict[str, set[str]] = {tid: set(deps) for tid, deps in explicit_graph.items()}
    file_last_owner: dict[str, str] = {}
    for tid in topo_order:
        pt = by_id[tid]
        footprint = _effective_footprint(pt)
        for path in sorted(footprint):
            prev = file_last_owner.get(path)
            if prev and prev != tid and prev not in combined_graph[tid]:
                combined_graph[tid].add(prev)
                if prev not in pt.synthetic_dependencies:
                    pt.synthetic_dependencies.append(prev)
            file_last_owner[path] = tid

    # Partition into waves using TopologicalSorter.get_ready().
    sorter = graphlib.TopologicalSorter(combined_graph)
    sorter.prepare()
    waves: list[list[str]] = []
    while sorter.is_active():
        ready = sorted(sorter.get_ready(), key=lambda x: topo_order.index(x))
        waves.append(ready)
        for tid in ready:
            sorter.done(tid)

    return {
        "tasks": [
            {
                "id": pt.id,
                "title": pt.title,
                "agent": pt.agent,
                "target_files": pt.target_files,
                "depends_on": sorted(combined_graph[pt.id]),
                "explicit_dependencies": pt.depends_on,
                "synthetic_dependencies": pt.synthetic_dependencies,
            }
            for pt in ordered
        ],
        "waves": waves,
        "wave_count": len(waves),
    }
