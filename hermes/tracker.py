"""System-of-record adapters. Hermes talks to `WorkTracker`; Asana is one implementation.

Every write is idempotent and is confirmed by reading the record back. A write that cannot be confirmed raises, so
the caller keeps it queued and never reports it as saved.
"""

from __future__ import annotations

import abc
import datetime as dt
import hashlib
import json
import os
import time
import urllib.error
import urllib.parse
import urllib.request
from dataclasses import asdict, dataclass
from pathlib import Path
from typing import Any, Callable

from hermes.contract import split_notes, with_state
from hermes.redaction import redact_text


class TrackerError(Exception):
    """Base class for system-of-record failures."""


class TrackerUnavailable(TrackerError):
    """The record could not be reached or confirmed. Safe to try again."""


class TrackerAccessDenied(TrackerUnavailable):
    """The credential does not work. Queued writes wait, and an operator is told."""


class TrackerRejected(TrackerError):
    """The record refused the request. Trying again will not help."""


@dataclass(frozen=True)
class TrackedTask:
    id: str
    name: str
    notes: str = ""
    completed: bool = False
    parent_id: str = ""
    section: str = ""
    url: str = ""
    due_on: str = ""
    depends_on: tuple[str, ...] = ()


def _same(a: str, b: str) -> bool:
    return a.split() == b.split()


class WorkTracker(abc.ABC):
    """Provider-neutral contract. Implementations supply five primitives; the safety rules live here."""

    project_id: str

    @abc.abstractmethod
    def workstreams(self) -> list[TrackedTask]: ...

    @abc.abstractmethod
    def deliverables(self, workstream_id: str) -> list[TrackedTask]: ...

    @abc.abstractmethod
    def get(self, task_id: str) -> TrackedTask: ...

    @abc.abstractmethod
    def comments(self, task_id: str) -> list[str]: ...

    @abc.abstractmethod
    def _write(self, op: str, task_id: str, value: Any) -> None:
        """op is 'notes', 'comment' or 'complete'."""

    def _deliverable(self, task_id: str) -> TrackedTask:
        task = self.get(task_id)
        if not task.parent_id:
            raise TrackerRejected("refusing to change a workstream: only its deliverables can be updated or completed")
        if task.parent_id not in {w.id for w in self.workstreams()}:
            raise TrackerRejected("refusing to change a task outside the configured project")
        return task

    def set_state(self, task_id: str, state: dict[str, Any]) -> None:
        """Replace Hermes's own block and leave everything a person wrote as it was."""
        before = self._deliverable(task_id)
        wanted = with_state(before.notes, state)
        if not _same(before.notes, wanted):
            self._write("notes", task_id, wanted)
            after = self.get(task_id)
            if split_notes(after.notes)[1] != split_notes(wanted)[1]:
                raise TrackerUnavailable("state was sent but the record does not show it yet")

    def comment_once(self, task_id: str, key: str, text: str) -> None:
        """Post a comment at most once, found again by its marker even if the first reply was lost."""
        self._deliverable(task_id)
        marker = f"[hermes:{key}]"
        if any(marker in c for c in self.comments(task_id)):
            return
        self._write("comment", task_id, f"{redact_text(text)}\n{marker}")
        if not any(marker in c for c in self.comments(task_id)):
            raise TrackerUnavailable("comment was sent but the record does not show it yet")

    def complete(self, task_id: str) -> None:
        if not self._deliverable(task_id).completed:
            self._write("complete", task_id, True)
            if not self.get(task_id).completed:
                raise TrackerUnavailable("completion was sent but the record does not show it yet")


HttpCall = Callable[[str, str, bytes | None, dict[str, str], int], tuple[int, dict[str, str], bytes]]


def _http(method: str, url: str, body: bytes | None, headers: dict[str, str], timeout: int) -> tuple[int, dict[str, str], bytes]:
    req = urllib.request.Request(url, data=body, headers=headers, method=method)
    try:
        with urllib.request.urlopen(req, timeout=timeout) as resp:
            return int(resp.status), dict(resp.headers), resp.read()
    except urllib.error.HTTPError as exc:
        return int(exc.code), dict(exc.headers or {}), exc.read()


class AsanaTracker(WorkTracker):
    """Asana REST adapter. The token is read from the environment and never stored, logged or given to an agent."""

    BASE = "https://app.asana.com/api/1.0"
    FIELDS = "name,notes,completed,due_on,parent.gid,permalink_url,memberships.section.name,memberships.project.gid,dependencies.gid"

    def __init__(
        self,
        project_id: str,
        *,
        token: str | None = None,
        http: HttpCall | None = None,
        sleep: Callable[[float], None] = time.sleep,
        tries: int = 4,
    ) -> None:
        self.project_id = project_id
        self._token = (token if token is not None else os.environ.get("ASANA_ACCESS_TOKEN", "")).strip()
        if not self._token:
            raise TrackerRejected("ASANA_ACCESS_TOKEN is not set")
        self._http, self._sleep, self._tries = http or _http, sleep, tries

    def _call(self, method: str, path: str, *, params: dict[str, Any] | None = None, data: dict[str, Any] | None = None) -> dict[str, Any]:
        url = f"{self.BASE}{path}" + (f"?{urllib.parse.urlencode(params)}" if params else "")
        body = json.dumps({"data": data}).encode() if data is not None else None
        headers = {"Authorization": f"Bearer {self._token}", "Accept": "application/json", "Content-Type": "application/json"}
        # A POST whose reply was lost may have worked, so it is never repeated here. The caller looks for it first.
        tries = 1 if method == "POST" else self._tries
        reason = ""
        for attempt in range(tries):
            wait = min(2.0**attempt, 30.0)
            try:
                status, reply, raw = self._http(method, url, body, headers, 20)
            except (OSError, TimeoutError) as exc:
                reason = f"Asana could not be reached ({type(exc).__name__})"
            else:
                if 200 <= status < 300:
                    try:
                        return json.loads(raw)
                    except ValueError:
                        reason = "Asana sent an unreadable reply"
                elif status == 429 or status >= 500:
                    reason = f"Asana answered {status}"
                    after = {k.lower(): v for k, v in reply.items()}.get("retry-after", "")
                    if after.isdigit():
                        wait = min(float(after), 60.0)
                elif status in (401, 403):
                    raise TrackerAccessDenied(f"Asana did not accept Hermes's access ({status})")
                else:
                    raise TrackerRejected(f"Asana refused the request ({status})")
            if attempt + 1 < tries:
                self._sleep(wait)
        raise TrackerUnavailable(reason)

    def _pages(self, path: str, fields: str) -> list[dict[str, Any]]:
        out: list[dict[str, Any]] = []
        params: dict[str, Any] = {"opt_fields": fields, "limit": 100}
        while True:
            page = self._call("GET", path, params=params)
            out += page["data"]
            if not page.get("next_page"):
                return out
            params["offset"] = page["next_page"]["offset"]

    @staticmethod
    def _task(d: dict[str, Any], project_id: str) -> TrackedTask:
        member = next((m for m in d.get("memberships") or [] if (m.get("project") or {}).get("gid") == project_id), {})
        return TrackedTask(
            id=d["gid"],
            name=d.get("name") or "",
            notes=d.get("notes") or "",
            completed=d.get("completed") is True,
            parent_id=(d.get("parent") or {}).get("gid", ""),
            section=(member.get("section") or {}).get("name", ""),
            url=d.get("permalink_url") or "",
            due_on=d.get("due_on") or "",
            depends_on=tuple(x["gid"] for x in d.get("dependencies") or []),
        )

    def workstreams(self) -> list[TrackedTask]:
        rows = [self._task(d, self.project_id) for d in self._pages(f"/projects/{self.project_id}/tasks", self.FIELDS)]
        return [t for t in rows if not t.parent_id]

    def deliverables(self, workstream_id: str) -> list[TrackedTask]:
        return [self._task(d, self.project_id) for d in self._pages(f"/tasks/{workstream_id}/subtasks", self.FIELDS)]

    def get(self, task_id: str) -> TrackedTask:
        return self._task(self._call("GET", f"/tasks/{task_id}", params={"opt_fields": self.FIELDS})["data"], self.project_id)

    def comments(self, task_id: str) -> list[str]:
        rows = self._pages(f"/tasks/{task_id}/stories", "text,resource_subtype")
        return [s.get("text") or "" for s in rows if s.get("resource_subtype") == "comment_added"]

    def _write(self, op: str, task_id: str, value: Any) -> None:
        if op == "comment":
            self._call("POST", f"/tasks/{task_id}/stories", data={"text": value})
        else:
            self._call("PUT", f"/tasks/{task_id}", data={"notes": value} if op == "notes" else {"completed": True})


class RelayTracker(WorkTracker):
    """For a host that may not hold a token: an authorized connector carries requests between files.

    Reads come from a dated snapshot of the record. A write becomes a request file and stays unconfirmed until a
    newer snapshot shows it, so a relay that never runs can never look like a saved result.
    """

    def __init__(self, project_id: str, folder: str | Path, *, clock: Callable[[], dt.datetime] | None = None, max_age_minutes: int = 30) -> None:
        self.project_id = project_id
        self.folder = Path(folder)
        (self.folder / "requests").mkdir(parents=True, exist_ok=True)
        self.clock = clock or (lambda: dt.datetime.now(dt.timezone.utc))
        self.max_age = dt.timedelta(minutes=max_age_minutes)

    def _snapshot(self) -> dict[str, Any]:
        try:
            snap = json.loads((self.folder / "snapshot.json").read_text(encoding="utf-8"))
            age = self.clock() - dt.datetime.fromisoformat(snap["fetched_at"])
        except (OSError, ValueError, KeyError, TypeError) as exc:
            raise TrackerUnavailable("no readable snapshot of the record") from exc
        if snap.get("project_id") != self.project_id:
            raise TrackerRejected("the snapshot is of another project")
        if not dt.timedelta(minutes=-2) <= age <= self.max_age:
            raise TrackerUnavailable("the snapshot of the record is out of date")
        return snap

    def _tasks(self) -> list[TrackedTask]:
        return [TrackedTask(**{**t, "depends_on": tuple(t.get("depends_on", ()))}) for t in self._snapshot()["tasks"]]

    def workstreams(self) -> list[TrackedTask]:
        return [t for t in self._tasks() if not t.parent_id]

    def deliverables(self, workstream_id: str) -> list[TrackedTask]:
        return [t for t in self._tasks() if t.parent_id == workstream_id]

    def get(self, task_id: str) -> TrackedTask:
        for t in self._tasks():
            if t.id == task_id:
                return t
        raise TrackerRejected("the task is not in the record")

    def comments(self, task_id: str) -> list[str]:
        return list(self._snapshot().get("comments", {}).get(task_id, []))

    def _write(self, op: str, task_id: str, value: Any) -> None:
        request = {"op": op, "task_id": task_id, "value": value}
        name = hashlib.sha256(json.dumps(request, sort_keys=True).encode()).hexdigest()[:16]
        (self.folder / "requests" / f"{name}.json").write_text(json.dumps(request, indent=2), encoding="utf-8")
        raise TrackerUnavailable("waiting for the connector to carry this change")

    @staticmethod
    def dump(tasks: list[TrackedTask]) -> list[dict[str, Any]]:
        return [asdict(t) for t in tasks]
