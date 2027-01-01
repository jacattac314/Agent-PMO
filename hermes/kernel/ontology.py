"""Palantir-style Operational Ontology: typed Objects, referential Links, and Lineage graph.

Zero third-party dependencies. Append-only JSONL persistence with POSIX advisory
locking, deep secret redaction, resilient corrupt-line recovery, and hub-isolated
BFS lineage traversal (`Repository`, `Task`, `Worktree`, `AgentRun`,
`VerificationVerdict`, `ApprovalAction`, `MergedCommit`, `PolicyRule`).
"""

from __future__ import annotations

import datetime as dt
import json
import threading
from collections import deque
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any

try:
    import fcntl
except ImportError:  # pragma: no cover - Windows fallback
    fcntl = None  # type: ignore[assignment]

from hermes.kernel.redaction import redact_structure

_ONTOLOGY_LOCK = threading.RLock()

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

HUB_OBJECT_TYPES: frozenset[str] = frozenset({"Repository", "PolicyRule"})


def _utc_now() -> str:
    return dt.datetime.now(dt.timezone.utc).isoformat()


def _sanitize_props(props: dict[str, Any]) -> dict[str, Any]:
    cleaned = redact_structure(props or {}, strip_sensitive_keys=True)
    return cleaned if isinstance(cleaned, dict) else {}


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
    """Append-only JSONL operational ontology store with locking, referential checks, and hub-isolated lineage."""

    def __init__(self, path: Path | str) -> None:
        self.path = Path(path).expanduser().resolve()
        self._objects: dict[str, dict[str, Any]] = {}
        self._links: list[dict[str, Any]] = []
        self._link_keys: set[tuple[str, str, str]] = set()
        self.corrupt_lines: int = 0
        if self.path.is_file():
            self._load()

    def _load(self) -> None:
        with _ONTOLOGY_LOCK:
            try:
                raw = self.path.read_text(encoding="utf-8", errors="replace")
            except OSError:
                return
            for line in raw.splitlines():
                if not line.strip():
                    continue
                try:
                    rec = json.loads(line)
                except (json.JSONDecodeError, TypeError):
                    self.corrupt_lines += 1
                    continue
                if not isinstance(rec, dict):
                    self.corrupt_lines += 1
                    continue
                kind = rec.get("kind")
                if kind == "object":
                    ot = rec.get("object_type")
                    oid = rec.get("object_id")
                    props = rec.get("properties")
                    if not isinstance(ot, str) or ot not in OBJECT_TYPES or not isinstance(oid, str) or not oid.strip():
                        self.corrupt_lines += 1
                        continue
                    if not isinstance(props, dict):
                        rec = dict(rec, properties={})
                    self._objects[oid] = rec
                elif kind == "link":
                    lt = rec.get("link_type")
                    src = rec.get("source_id")
                    dst = rec.get("target_id")
                    if (
                        not isinstance(lt, str)
                        or lt not in LINK_TYPES
                        or not isinstance(src, str)
                        or not isinstance(dst, str)
                        or not src.strip()
                        or not dst.strip()
                    ):
                        self.corrupt_lines += 1
                        continue
                    key = (lt, src, dst)
                    if key not in self._link_keys:
                        self._link_keys.add(key)
                        self._links.append(rec)
                else:
                    self.corrupt_lines += 1

    def _append(self, rec: dict[str, Any]) -> None:
        payload = json.dumps(rec, sort_keys=True) + "\n"
        with _ONTOLOGY_LOCK:
            self.path.parent.mkdir(parents=True, exist_ok=True)
            with self.path.open("a", encoding="utf-8") as fh:
                if fcntl is not None:
                    fcntl.flock(fh.fileno(), fcntl.LOCK_EX)
                try:
                    fh.write(payload)
                    fh.flush()
                finally:
                    if fcntl is not None:
                        fcntl.flock(fh.fileno(), fcntl.LOCK_UN)

    def put_object(self, obj: OntologyObject) -> OntologyObject:
        if obj.object_type not in OBJECT_TYPES:
            raise ValueError(f"Unknown ontology object_type '{obj.object_type}'")
        if not obj.object_id or not obj.object_id.strip():
            raise ValueError("object_id must be non-empty")
        rec = obj.to_record()
        with _ONTOLOGY_LOCK:
            self._objects[obj.object_id] = rec
            self._append(rec)
        return obj

    def put_link(self, link: OntologyLink) -> OntologyLink:
        if link.link_type not in LINK_TYPES:
            raise ValueError(f"Unknown ontology link_type '{link.link_type}'")
        with _ONTOLOGY_LOCK:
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
        with _ONTOLOGY_LOCK:
            return self._objects.get(object_id)

    def list_objects(self, object_type: str | None = None) -> list[dict[str, Any]]:
        with _ONTOLOGY_LOCK:
            vals = list(self._objects.values())
        if object_type:
            return [o for o in vals if o["object_type"] == object_type]
        return vals

    def lineage(self, root_id: str) -> dict[str, Any]:
        """Return the hub-isolated operational lineage subgraph reachable from `root_id`."""
        with _ONTOLOGY_LOCK:
            if root_id not in self._objects:
                raise KeyError(f"Unknown ontology object_id '{root_id}'")
            objects_snap = dict(self._objects)
            links_snap = list(self._links)
        adj: dict[str, list[dict[str, Any]]] = {}
        for link in links_snap:
            if link["source_id"] in objects_snap and link["target_id"] in objects_snap:
                adj.setdefault(link["source_id"], []).append(link)
                adj.setdefault(link["target_id"], []).append(link)

        visited: set[str] = {root_id}
        queue: deque[str] = deque([root_id])
        matched_links: list[dict[str, Any]] = []
        seen_link_keys: set[tuple[str, str, str]] = set()

        while queue:
            cur = queue.popleft()
            for link in adj.get(cur, ()):
                nxt = link["target_id"] if link["source_id"] == cur else link["source_id"]
                if nxt not in objects_snap:
                    continue
                key = (link["link_type"], link["source_id"], link["target_id"])
                if key not in seen_link_keys:
                    seen_link_keys.add(key)
                    matched_links.append(link)
                if nxt not in visited:
                    visited.add(nxt)
                    if objects_snap[nxt].get("object_type") not in HUB_OBJECT_TYPES:
                        queue.append(nxt)

        ordered_objects = [objects_snap[oid] for oid in sorted(visited)]
        return {
            "root_id": root_id,
            "objects": ordered_objects,
            "links": matched_links,
        }

    def export_snapshot(self) -> dict[str, Any]:
        """Export full ontology state for CLI inspection or Foundry Workshop UI rendering."""
        with _ONTOLOGY_LOCK:
            objs = list(self._objects.values())
            links = list(self._links)
            corrupt = self.corrupt_lines
        counts: dict[str, int] = {}
        for obj in objs:
            ot = obj["object_type"]
            counts[ot] = counts.get(ot, 0) + 1
        return {
            "object_types": sorted(OBJECT_TYPES),
            "counts": counts,
            "objects": objs,
            "links": links,
            "corrupt_lines": corrupt,
        }


def record_run_lineage(
    ontology_path: Path | str | None,
    *,
    repo_name: str,
    base_branch: str,
    task_id: str,
    task_title: str,
    wt_branch: str,
    base_commit: str,
    agent_name: str,
    agent_exit: int,
    sandbox_backend: str,
    verdict_status: str,
    secret_findings: int,
    problems: list[str],
    approval_id: str = "",
    approved: bool = False,
    approval_actor: str = "operator",
    approval_reason: str = "",
    commit_sha: str = "",
    verified_commit: str = "",
    merged: bool = False,
    authoritative: bool = True,
    source: str = "",
) -> None:
    """Persist a complete Task -> Worktree -> AgentRun -> Verdict -> Approval -> Commit lineage graph."""
    if ontology_path is None:
        return
    store = OntologyStore(ontology_path)
    repo_id = f"repo:{repo_name}"
    t_id = f"task:{task_id}"
    wt_id = f"wt:{task_id}"
    run_id = f"agent-run:{task_id}"
    ver_id = f"verdict:{task_id}"
    repo_props = {"name": repo_name, "branch": base_branch}
    existing_repo = store.get_object(repo_id)
    if not existing_repo or existing_repo.get("properties") != repo_props:
        store.put_object(OntologyObject("Repository", repo_id, repo_props))
    store.put_object(OntologyObject("Task", t_id, {"title": task_title, "task_id": task_id}))
    wt_props: dict[str, Any] = {
        "branch": wt_branch,
        "base_commit": base_commit,
        "base_branch": base_branch,
    }
    if verified_commit:
        wt_props["verified_commit"] = verified_commit
    store.put_object(OntologyObject("Worktree", wt_id, wt_props))
    store.put_object(
        OntologyObject(
            "AgentRun",
            run_id,
            {"agent": agent_name, "exit_code": agent_exit, "sandbox_backend": sandbox_backend},
        )
    )
    ver_props: dict[str, Any] = {
        "status": verdict_status,
        "secret_findings": secret_findings,
        "problems": list(problems),
        "authoritative": bool(authoritative),
    }
    if source:
        ver_props["source"] = source
    if verified_commit:
        ver_props["verified_commit"] = verified_commit
    store.put_object(OntologyObject("VerificationVerdict", ver_id, ver_props))
    store.put_link(OntologyLink("targets", t_id, repo_id))
    store.put_link(OntologyLink("isolates", t_id, wt_id))
    store.put_link(OntologyLink("executes_in", run_id, wt_id))
    store.put_link(OntologyLink("verifies", ver_id, run_id))
    if approval_id:
        apr_id = f"approval:{approval_id}"
        store.put_object(
            OntologyObject(
                "ApprovalAction",
                apr_id,
                {"action_type": "ApproveAndMerge", "actor": approval_actor, "approved": approved, "reason": approval_reason},
            )
        )
        store.put_link(OntologyLink("authorizes", apr_id, ver_id))
        if merged and commit_sha:
            c_id = f"commit:{commit_sha[:12]}"
            store.put_object(OntologyObject("MergedCommit", c_id, {"sha": commit_sha, "branch": base_branch}))
            store.put_link(OntologyLink("produces", apr_id, c_id))
