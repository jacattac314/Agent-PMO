"""Palantir-style Operational Ontology: typed Objects, referential Links, and Lineage graph.

Zero third-party dependencies. Append-only JSONL persistence so concurrent tools
and CI can inspect, diff, and render full object lineage (`Repository`, `Task`,
`Worktree`, `AgentRun`, `VerificationVerdict`, `ApprovalAction`, `MergedCommit`).
"""

from __future__ import annotations

import datetime as dt
import json
from collections import deque
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any

from hermes.kernel.redaction import redact_text

OBJECT_TYPES: frozenset[str] = frozenset(
    {
        "Repository",
        "Task",
        "Worktree",
        "AgentRun",
        "VerificationVerdict",
        "ApprovalAction",
        "MergedCommit",
        "PolicyRule",
    }
)

LINK_TYPES: frozenset[str] = frozenset(
    {
        "targets",
        "isolates",
        "executes_in",
        "verifies",
        "authorizes",
        "produces",
        "governed_by",
    }
)


def _utc_now() -> str:
    return dt.datetime.now(dt.timezone.utc).isoformat()


def _sanitize_props(props: dict[str, Any]) -> dict[str, Any]:
    clean: dict[str, Any] = {}
    for k, v in (props or {}).items():
        if isinstance(v, str):
            clean[str(k)] = redact_text(v)
        elif isinstance(v, list):
            clean[str(k)] = [redact_text(x) if isinstance(x, str) else x for x in v]
        elif isinstance(v, dict):
            clean[str(k)] = _sanitize_props(v)
        else:
            clean[str(k)] = v
    return clean


@dataclass(frozen=True)
class OntologyObject:
    object_type: str
    object_id: str
    properties: dict[str, Any] = field(default_factory=dict)
    created_at: str = field(default_factory=_utc_now)

    def to_record(self) -> dict[str, Any]:
        return {
            "kind": "object",
            "object_type": self.object_type,
            "object_id": self.object_id,
            "properties": _sanitize_props(self.properties),
            "created_at": self.created_at,
        }


@dataclass(frozen=True)
class OntologyLink:
    link_type: str
    source_id: str
    target_id: str
    properties: dict[str, Any] = field(default_factory=dict)
    created_at: str = field(default_factory=_utc_now)

    def to_record(self) -> dict[str, Any]:
        return {
            "kind": "link",
            "link_type": self.link_type,
            "source_id": self.source_id,
            "target_id": self.target_id,
            "properties": _sanitize_props(self.properties),
            "created_at": self.created_at,
        }


class OntologyStore:
    """Append-only JSONL operational ontology store with referential link checks and lineage BFS."""

    def __init__(self, path: Path | str) -> None:
        self.path = Path(path).expanduser().resolve()
        self._objects: dict[str, dict[str, Any]] = {}
        self._links: list[dict[str, Any]] = []
        self._link_keys: set[tuple[str, str, str]] = set()
        if self.path.is_file():
            self._load()

    def _load(self) -> None:
        for line in self.path.read_text(encoding="utf-8").splitlines():
            if not line.strip():
                continue
            rec = json.loads(line)
            if rec.get("kind") == "object":
                self._objects[rec["object_id"]] = rec
            elif rec.get("kind") == "link":
                key = (rec["link_type"], rec["source_id"], rec["target_id"])
                if key not in self._link_keys:
                    self._link_keys.add(key)
                    self._links.append(rec)

    def _append(self, rec: dict[str, Any]) -> None:
        self.path.parent.mkdir(parents=True, exist_ok=True)
        with self.path.open("a", encoding="utf-8") as fh:
            fh.write(json.dumps(rec, sort_keys=True) + "\n")

    def put_object(self, obj: OntologyObject) -> OntologyObject:
        if obj.object_type not in OBJECT_TYPES:
            raise ValueError(f"Unknown ontology object_type '{obj.object_type}'")
        if not obj.object_id or not obj.object_id.strip():
            raise ValueError("object_id must be non-empty")
        rec = obj.to_record()
        self._objects[obj.object_id] = rec
        self._append(rec)
        return obj

    def put_link(self, link: OntologyLink) -> OntologyLink:
        if link.link_type not in LINK_TYPES:
            raise ValueError(f"Unknown ontology link_type '{link.link_type}'")
        if link.source_id not in self._objects:
            raise ValueError(f"Dangling link source_id '{link.source_id}'")
        if link.target_id not in self._objects:
            raise ValueError(f"Dangling link target_id '{link.target_id}'")
        key = (link.link_type, link.source_id, link.target_id)
        if key not in self._link_keys:
            rec = link.to_record()
            self._link_keys.add(key)
            self._links.append(rec)
            self._append(rec)
        return link

    def get_object(self, object_id: str) -> dict[str, Any] | None:
        return self._objects.get(object_id)

    def list_objects(self, object_type: str | None = None) -> list[dict[str, Any]]:
        vals = list(self._objects.values())
        if object_type:
            return [o for o in vals if o["object_type"] == object_type]
        return vals

    def lineage(self, root_id: str) -> dict[str, Any]:
        """Return the connected operational lineage subgraph reachable from `root_id`."""
        if root_id not in self._objects:
            raise KeyError(f"Unknown ontology object_id '{root_id}'")
        adj: dict[str, list[dict[str, Any]]] = {}
        for link in self._links:
            adj.setdefault(link["source_id"], []).append(link)
            adj.setdefault(link["target_id"], []).append(link)

        visited: set[str] = {root_id}
        queue: deque[str] = deque([root_id])
        matched_links: list[dict[str, Any]] = []
        seen_link_keys: set[tuple[str, str, str]] = set()

        while queue:
            cur = queue.popleft()
            for link in adj.get(cur, ()):
                key = (link["link_type"], link["source_id"], link["target_id"])
                if key not in seen_link_keys:
                    seen_link_keys.add(key)
                    matched_links.append(link)
                nxt = link["target_id"] if link["source_id"] == cur else link["source_id"]
                if nxt not in visited and nxt in self._objects:
                    visited.add(nxt)
                    queue.append(nxt)

        ordered_objects = [self._objects[oid] for oid in sorted(visited)]
        return {
            "root_id": root_id,
            "objects": ordered_objects,
            "links": matched_links,
        }

    def export_snapshot(self) -> dict[str, Any]:
        """Export full ontology state for CLI inspection or Foundry Workshop UI rendering."""
        counts: dict[str, int] = {}
        for obj in self._objects.values():
            ot = obj["object_type"]
            counts[ot] = counts.get(ot, 0) + 1
        return {
            "object_types": sorted(OBJECT_TYPES),
            "counts": counts,
            "objects": list(self._objects.values()),
            "links": list(self._links),
        }
