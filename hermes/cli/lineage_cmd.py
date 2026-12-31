"""`hermes lineage` — inspect Palantir-style Operational Ontology objects and run lineage."""

from __future__ import annotations

import json
from pathlib import Path

from hermes.kernel.config import load_repo_config
from hermes.kernel.ontology import OntologyStore


def run_lineage_command(
    *,
    target_id: str | None = None,
    repo: str = ".",
    ontology_file: str | None = None,
    as_json: bool = False,
) -> int:
    resolved_ontology = ontology_file
    if not resolved_ontology:
        try:
            cfg = load_repo_config(repo)
            resolved_ontology = cfg.ontology
        except ValueError as exc:
            msg = str(exc)
            print(json.dumps({"error": msg}, indent=2) if as_json else f"Error: {msg}")
            return 1
    if not resolved_ontology:
        resolved_ontology = str((Path(repo).expanduser().resolve() / ".hermes" / "ontology.jsonl"))

    try:
        store = OntologyStore(Path(resolved_ontology))
    except OSError as exc:
        msg = f"failed to read ontology store: {exc}"
        print(json.dumps({"error": msg}, indent=2) if as_json else f"Error: {msg}")
        return 1
    if target_id:
        try:
            graph = store.lineage(target_id)
        except KeyError as exc:
            msg = str(exc.args[0]) if exc.args else str(exc)
            if as_json:
                print(json.dumps({"error": msg}, indent=2))
            else:
                print(f"Error: {msg}")
            return 1
        if as_json:
            print(json.dumps(graph, indent=2))
        else:
            print(f"Hermes Lineage: {graph['root_id']} ({len(graph['objects'])} objects, {len(graph['links'])} links)")
            for obj in graph["objects"]:
                props = ", ".join(f"{k}={v}" for k, v in list(obj["properties"].items())[:4])
                print(f"  [{obj['object_type']}] {obj['object_id']} ({props})")
            print("Links:")
            for lk in graph["links"]:
                print(f"  {lk['source_id']} --{lk['link_type']}--> {lk['target_id']}")
        return 0

    snap = store.export_snapshot()
    if as_json:
        print(json.dumps(snap, indent=2))
    else:
        print(f"Hermes Ontology Explorer ({resolved_ontology})")
        for ot, cnt in sorted(snap["counts"].items()):
            print(f"  {ot:20s}: {cnt}")
        tasks = [o for o in snap["objects"] if o["object_type"] == "Task"]
        if tasks:
            print("Tasks:")
            for t in tasks[-10:]:
                print(f"  {t['object_id']} | {t['properties'].get('title', '')}")
    return 0
