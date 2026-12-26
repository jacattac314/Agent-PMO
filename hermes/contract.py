"""Delivery contracts: what a tracked deliverable must state before Hermes may delegate it.

A contract is plain text in the deliverable's notes, so a person can read and edit it. Hermes writes only the
state block at the end, and that block is never part of the contract's identity.
"""

from __future__ import annotations

import hashlib
import re
from dataclasses import dataclass, field
from pathlib import PurePosixPath
from typing import Any

from hermes.policy import AGENT_ACTORS

BLOCK_START = "--- HERMES STATE (written by Hermes, do not edit) ---"
BLOCK_END = "--- END HERMES STATE ---"
_BLOCK = re.compile(re.escape(BLOCK_START) + r".*?" + re.escape(BLOCK_END), re.S)
_FIELD = re.compile(
    r"^(objective|acceptance criteria|expected evidence|depends on|allowed paths|minimum tests|value|risk|"
    r"approved by|agent|deadline)\s*:\s*(.*)$",
    re.I,
)
_CRITERION = re.compile(r"^[-*]\s*(AC\d+)\s*\[(review|check:[a-z0-9_-]+)\]\s*(.+)$", re.I)


WAITING = "waiting for operator approval"
STANDING = "standing approval"  # set only by Hermes from the operator's own config, never read from the record
_REFUSED = {"no", "none", "hold", "on hold", "wait", "not yet", "pending", "declined", "rejected", "n/a", "tbd"}


def split_notes(notes: str) -> tuple[str, dict[str, str]]:
    """Return the human-written part and the fields of Hermes's own state block."""
    match = _BLOCK.search(notes or "")
    state: dict[str, str] = {}
    if match:
        for line in match.group(0).splitlines()[1:-1]:
            key, sep, value = line.partition(":")
            if sep:
                state[key.strip().lower()] = value.strip()
    return _BLOCK.sub("", notes or "").strip(), state


def with_state(notes: str, state: dict[str, Any]) -> str:
    human, _ = split_notes(notes)
    lines = [f"{k}: {' '.join(str(v).split())}" for k, v in state.items() if v not in (None, "")]
    return "\n".join([human, "", BLOCK_START, *lines, BLOCK_END]).strip()


def contract_hash(name: str, notes: str) -> str:
    human, _ = split_notes(notes)
    return hashlib.sha256(" ".join(f"{name}\n{human}".split()).encode()).hexdigest()


@dataclass(frozen=True)
class Criterion:
    id: str
    how: str  # "review" or "check:<name>"
    text: str

    @property
    def check(self) -> str:
        return self.how.split(":", 1)[1] if self.how.startswith("check:") else ""


@dataclass(frozen=True)
class Contract:
    objective: str = ""
    criteria: tuple[Criterion, ...] = ()
    expected_evidence: str = ""
    depends_on: tuple[str, ...] = ()
    allowed_paths: tuple[str, ...] = ()
    minimum_tests: int = 0
    value: int = 0
    risk: str = ""
    approved_by: str = ""
    agent: str = "auto"
    deadline: str = ""
    problems: tuple[str, ...] = field(default=())

    @property
    def checks(self) -> list[str]:
        return list(dict.fromkeys(c.check for c in self.criteria if c.check))


def _number(raw: str, name: str, low: int, high: int, problems: list[str]) -> int:
    if raw.isdigit() and low <= int(raw) <= high:
        return int(raw)
    problems.append(f"{name} must be a whole number from {low} to {high}")
    return 0


def safe_path(path: str) -> bool:
    p = PurePosixPath(path)
    return bool(p.parts) and not p.is_absolute() and ".." not in p.parts and p.parts[0] != ".git"  # "." has no parts


def paths_overlap(a: str, b: str) -> bool:
    x, y = PurePosixPath(a).parts, PurePosixPath(b).parts
    n = min(len(x), len(y))
    return x[:n] == y[:n]


def path_allowed(path: str, allowed: tuple[str, ...] | list[str]) -> bool:
    """A file is in scope when it is an allowed path or sits inside an allowed folder."""
    parts = PurePosixPath(path).parts
    return any(parts[: len(PurePosixPath(a).parts)] == PurePosixPath(a).parts for a in allowed)


def parse_contract(notes: str, checks: dict[str, Any]) -> Contract:
    """Parse a contract and list everything that stops it being ready. Unknown checks fail closed."""
    human, _ = split_notes(notes)
    raw: dict[str, str] = {}
    criteria: list[Criterion] = []
    problems: list[str] = []
    current = ""
    for line in human.splitlines():
        text = line.strip()
        found = _FIELD.match(text)
        if found:
            current = found.group(1).lower()
            if current in raw:
                problems.append(f"{current} is given twice")
            raw[current] = found.group(2).strip()
        elif current == "acceptance criteria" and text:
            item = _CRITERION.match(text)
            if item:
                criteria.append(Criterion(item.group(1).upper(), item.group(2).lower(), item.group(3).strip()))
            else:
                problems.append(f"acceptance criterion not understood: {text[:80]}")
        elif text and current and current != "approved by":  # stray text must never read as an approver
            raw[current] = f"{raw[current]} {text}".strip()

    def listed(key: str) -> tuple[str, ...]:
        return tuple(v.strip() for v in raw.get(key, "").split(",") if v.strip() and v.strip().lower() != "none")

    for key in ("objective", "expected evidence", "depends on"):
        if not raw.get(key):
            problems.append(f"{key} is missing")
    if not criteria:
        problems.append("acceptance criteria are missing")
    if len({c.id for c in criteria}) != len(criteria):
        problems.append("acceptance criteria share an ID")
    if not any(c.check for c in criteria):
        problems.append("at least one acceptance criterion must be proven by a configured check")
    paths = listed("allowed paths")
    if not paths:
        problems.append("allowed paths are missing")
    problems += [f"allowed path is unsafe: {p}" for p in paths if not safe_path(p)]
    for name in dict.fromkeys(c.check for c in criteria if c.check):
        if name not in checks:
            problems.append(f"check '{name}' is not configured")
            continue
        for guarded in checks[name].get("protects", []):
            if any(paths_overlap(guarded, p) for p in paths):
                problems.append(f"allowed paths would let the agent edit the check '{name}'")
    risk = raw.get("risk", "").lower()
    if risk not in ("reversible", "sensitive"):
        problems.append("risk must be 'reversible' or 'sensitive'")
    approver = raw.get("approved by", "")
    if not approver or approver.strip().lower() == STANDING:
        approver = ""
        problems.append(WAITING)
    elif approver.strip(" .").lower() in _REFUSED:
        approver = ""
        problems.append("held by the operator")
    elif approver.strip().lower() in AGENT_ACTORS | {"hermes"}:
        problems.append("an agent cannot approve a deliverable")
    return Contract(
        objective=raw.get("objective", ""),
        criteria=tuple(criteria),
        expected_evidence=raw.get("expected evidence", ""),
        depends_on=listed("depends on"),
        allowed_paths=paths,
        minimum_tests=_number(raw.get("minimum tests", ""), "minimum tests", 1, 10000, problems),
        value=_number(raw.get("value", ""), "value", 1, 100, problems),
        risk=risk,
        approved_by=approver,
        agent=(raw.get("agent") or "auto").lower(),
        deadline=raw.get("deadline", ""),
        problems=tuple(problems),
    )
