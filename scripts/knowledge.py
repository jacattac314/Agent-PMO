#!/usr/bin/env python3
"""Shared project memory for Claude, Gemini and ChatGPT. See AGENTS.md.

Each finding is one file in knowledge/records/ that is never edited. STATE.json and MEMORY.md
are generated from those files, so agents never edit the same file by hand.

  knowledge.py add < records.json     save one record or a list of them
  knowledge.py claim TOPIC --agent A  take a task, after looking at every branch on origin
  knowledge.py search WORDS           find records
  knowledge.py build                  rebuild STATE.json and MEMORY.md
  knowledge.py check [--base REF]     verify everything; CI runs this
"""

from __future__ import annotations

import argparse
import difflib
import hashlib
import ipaddress
import json
import re
import subprocess
import sys
from datetime import datetime, timedelta, timezone
from pathlib import Path

RECORDS = "knowledge/records"
AGENTS = ("claude", "gemini", "chatgpt")
KINDS = {"task": "Tasks", "decision": "Decisions", "requirement": "Owner requirements", "defect": "Known defects",
         "fact": "Facts", "failure": "Approaches that failed", "research": "Research"}
TASK_VALUES = ("open", "active", "blocked", "done")
TEXT = ("topic", "kind", "value", "claim", "agent", "source", "recorded_at", "confidence")
LISTS = ("evidence", "depends_on", "supersedes")
SLUG = re.compile(r"[a-z0-9]+(?:[.-][a-z0-9]+)*")
REF = re.compile(r"[0-9a-f]{7,40}|https://\S+")
PRIVATE = {
    "an email address": re.compile(r"[\w.+-]+@[\w-]+\.[a-z]{2,}", re.I),
    "a tailnet hostname": re.compile(r"[\w-]+\.ts\.net", re.I),
    "a home folder path": re.compile(r"(?:/Users|/home)/(?!user\b)\w+|C:\\Users\\\w+"),
    "a secret": re.compile(r"\b(?:gh[pousr]_\w{20,}|github_pat_\w{20,}|sk-[\w-]{20,}|xox[abprs]-[\w-]{10,}|AKIA[A-Z0-9]{16}|AIza[\w-]{30,}|tskey-[\w-]{10,})|-----BEGIN"),
}
IP = re.compile(r"\b\d{1,3}(?:\.\d{1,3}){3}\b")
TAILNET = ipaddress.ip_network("100.64.0.0/10")


class Refused(ValueError):
    """The record breaks a rule, so nothing was saved."""


def record_id(record: dict) -> str:
    body = json.dumps(record, sort_keys=True, ensure_ascii=False).encode()
    return f"{record['topic']}--{record['agent']}-{hashlib.sha256(body).hexdigest()[:10]}"


def _plain(text: str) -> str:
    return " ".join(re.findall(r"[a-z0-9]+", text.lower()))


def _private(text: str) -> str:
    for name, pattern in PRIVATE.items():
        if pattern.search(text):
            return name
    for raw in IP.findall(text):
        try:
            if ipaddress.ip_address(raw) in TAILNET:
                return "a tailnet address"
        except ValueError:
            pass
    return ""


def validate(record: object) -> None:
    """Check one record on its own."""
    if not isinstance(record, dict):
        raise Refused("a record must be a JSON object")
    for key in record:
        if key not in TEXT + LISTS:
            raise Refused(f"unknown field: {key}")
    for key in TEXT:
        if not isinstance(record.get(key), str) or not record[key].strip():
            raise Refused(f"missing {key}")
    for key in LISTS:
        if not isinstance(record.get(key), list):
            raise Refused(f"{key} must be a list")
    if not all(isinstance(name, str) for key in ("depends_on", "supersedes") for name in record[key]):
        raise Refused("depends_on and supersedes must list names")
    if not SLUG.fullmatch(record["topic"]):
        raise Refused("topic must be lowercase words joined by - or .")
    if record["kind"] not in KINDS:
        raise Refused(f"kind must be one of: {', '.join(KINDS)}")
    if record["agent"] not in AGENTS:
        raise Refused(f"agent must be one of: {', '.join(AGENTS)}")
    if record["confidence"] not in ("low", "medium", "high"):
        raise Refused("confidence must be low, medium or high")
    try:
        stamp = datetime.fromisoformat(record["recorded_at"].replace("Z", "+00:00"))
    except ValueError:
        raise Refused("recorded_at must be an ISO 8601 time") from None
    if stamp.utcoffset() is None:
        raise Refused("recorded_at needs a time zone")
    if stamp > datetime.now(timezone.utc) + timedelta(minutes=5):
        raise Refused("recorded_at is in the future")
    for item in record["evidence"]:
        if (not isinstance(item, dict) or set(item) != {"check", "result", "ref"}
                or not all(isinstance(v, str) and v.strip() for v in item.values()) or not REF.fullmatch(item["ref"])):
            raise Refused("each evidence item needs check, result, and ref (a commit or an https link)")
    if record["kind"] == "task":
        if record["value"] not in TASK_VALUES:
            raise Refused(f"a task's value must be one of: {', '.join(TASK_VALUES)}")
        if record["value"] == "done" and not record["evidence"]:
            raise Refused("a finished task needs evidence")
    found = _private(json.dumps(record, ensure_ascii=False))
    if found:
        raise Refused(f"private information: the record contains {found}, and this repository is public")


class Store:
    def __init__(self, root: Path) -> None:
        self.root = Path(root)
        self.dir = self.root / RECORDS

    def load(self) -> dict[str, dict]:
        return {p.stem: json.loads(p.read_text(encoding="utf-8")) for p in sorted(self.dir.glob("*.json"))}

    # Rules that depend on the other records

    @staticmethod
    def current(records: dict[str, dict]) -> dict[str, dict]:
        """Records that no other record has replaced."""
        replaced = {old for r in records.values() for old in r["supersedes"]}
        return {rid: r for rid, r in records.items() if rid not in replaced}

    @staticmethod
    def _links(rid: str, record: dict, records: dict[str, dict]) -> None:
        topics = {r["topic"] for r in records.values()}
        for topic in record["depends_on"]:
            if topic not in topics:
                raise Refused(f"unknown topic in depends_on: {topic}")
        for old in record["supersedes"]:
            if old not in records or old == rid:
                raise Refused(f"unknown record in supersedes: {old}")
            if records[old]["topic"] != record["topic"]:
                raise Refused(f"{old} is about a different topic")
            if records[old]["agent"] != record["agent"] and not record["evidence"]:
                raise Refused("replacing another agent's record needs evidence")

    def add(self, new: list[dict], *, rebuild: bool = True) -> list[str]:
        """Save all the records, or none of them."""
        records = self.load()
        ids = []
        for record in new:
            validate(record)
            rid = record_id(record)
            replaced = set(record["supersedes"])
            for other_id, other in self.current(records).items():
                if other_id in replaced:
                    continue
                same = other["topic"] == record["topic"]
                if same and other["kind"] == record["kind"] == "task" and other["value"] == record["value"] == "active":
                    if other["agent"] != record["agent"]:
                        raise Refused(f"{record['topic']} is already claimed by {other['agent']}")
                if same and other["agent"] == record["agent"]:
                    if _plain(other["value"]) == _plain(record["value"]) and bool(other["evidence"]) >= bool(record["evidence"]):
                        raise Refused(f"already recorded as {other_id}")
                    raise Refused(f"you already have a record on this topic; add {other_id} to supersedes")
                if not same and difflib.SequenceMatcher(None, _plain(other["claim"]), _plain(record["claim"])).ratio() > 0.9:
                    raise Refused(f"this looks like {other['topic']}; use that topic so the records can be compared")
            records[rid] = record
            ids.append(rid)
        for rid in ids:
            self._links(rid, records[rid], records)
        self.dir.mkdir(parents=True, exist_ok=True)
        for rid in ids:
            text = json.dumps(records[rid], indent=2, ensure_ascii=False) + "\n"
            (self.dir / f"{rid}.json").write_text(text, encoding="utf-8")
        if rebuild:
            self.build()
        return ids

    # Generated files

    def state(self) -> dict:
        records = self.load()
        topics: dict[str, dict] = {}
        for rid, r in sorted(self.current(records).items()):
            topics.setdefault(r["topic"], {})[rid] = r
        out = {}
        for topic, group in sorted(topics.items()):
            positions = {}
            for rid, r in group.items():
                p = positions.setdefault(_plain(r["value"]), {"value": r["value"], "claim": r["claim"], "agents": [], "sources": [], "evidence": [], "records": []})
                p["agents"].append(r["agent"])
                p["records"].append(rid)
                p["sources"].append(r["source"])
                p["evidence"] += [{"agent": r["agent"], **item} for item in r["evidence"]]
            for p in positions.values():
                proven = len({item["agent"] for item in p["evidence"]})
                p["status"] = "verified" if proven > 1 else "tested" if proven else "reported"
            first = next(iter(group.values()))
            if len(positions) > 1:
                out[topic] = {"kind": first["kind"], "status": "disputed", "positions": list(positions.values())}
            else:
                out[topic] = {"kind": first["kind"], **next(iter(positions.values()))}
        digest = hashlib.sha256("\n".join(sorted(records)).encode()).hexdigest()[:12]
        counts: dict[str, int] = {}
        for t in out.values():
            counts[t["status"]] = counts.get(t["status"], 0) + 1
        return {
            "about": "Generated by scripts/knowledge.py. Do not edit. Read AGENTS.md first.",
            "state_id": digest,
            "as_of": max((r["recorded_at"] for r in records.values()), default=None),
            "counts": dict(sorted(counts.items())),
            "topics": out,
        }

    def memory(self, state: dict) -> str:
        records = self.load()
        lines = ["# Project memory", "", "Generated by `scripts/knowledge.py`. Do not edit. Read [AGENTS.md](AGENTS.md) first.", "",
                 f"State `{state['state_id']}`, latest record {state['as_of']}.", "",
                 "**verified**: two agents each have evidence. **tested**: one does. **reported**: nobody has shown evidence. **disputed**: agents disagree.", ""]

        def entry(topic: str, p: dict) -> str:
            links = " ".join(f"[source]({s})" if s.startswith("https://") else f"({s})" for s in dict.fromkeys(p["sources"]))
            return f"- `{topic}`: **{p['value']}**. {p['claim']} *{p['status']}, {', '.join(sorted(set(p['agents'])))}* {links}"

        def section(title: str, body: list[str]) -> None:
            if body:
                lines.extend([f"## {title}", "", *body, ""])

        section("Disputed", [entry(t, p) for t, s in state["topics"].items() if s["status"] == "disputed" for p in s["positions"]])
        for kind, title in KINDS.items():
            section(title, [entry(t, s) for t, s in state["topics"].items() if s["kind"] == kind and s["status"] != "disputed"])
        old = [rid for rid in records if rid not in self.current(records)]
        section("Replaced", [f"- `{rid}`: {records[rid]['value']}" for rid in old])
        return "\n".join(lines)

    def _outputs(self) -> dict[str, str]:
        state = self.state()
        return {"STATE.json": json.dumps(state, indent=2, ensure_ascii=False) + "\n", "MEMORY.md": self.memory(state)}

    def build(self) -> None:
        for name, text in self._outputs().items():
            (self.root / name).write_text(text, encoding="utf-8")

    def check(self, base: str | None = None, *, mode: str = "main") -> list[str]:
        """Return every broken rule. Disputes are allowed, so they are not listed here."""
        if mode not in ("main", "pr"):
            raise Refused(f"unknown check mode: {mode}")
        errors = []
        records = self.load()
        for rid, record in records.items():
            try:
                validate(record)
                if record_id(record) != rid:
                    raise Refused("was edited or renamed; add a new record that replaces it")
                self._links(rid, record, records)
            except Refused as exc:
                errors.append(f"{rid}: {exc}")
        if errors:
            return errors
        holders: dict[str, set[str]] = {}
        for r in self.current(records).values():
            if r["kind"] == "task" and r["value"] == "active":
                holders.setdefault(r["topic"], set()).add(r["agent"])
        errors += [f"{t}: claimed by {' and '.join(sorted(a))}" for t, a in holders.items() if len(a) > 1]
        if mode == "main":
            for name, text in self._outputs().items():
                path = self.root / name
                if not path.exists() or path.read_text(encoding="utf-8") != text:
                    errors.append(f"{name} is out of date; run: python3 scripts/knowledge.py build")
        if base:
            if mode == "pr":
                touched = self._git("diff", "--name-only", f"{base}...HEAD", "--", "STATE.json", "MEMORY.md")
                errors += [
                    f"{path}: do not edit generated summary on a PR branch; it is rebuilt automatically on main"
                    for path in touched.splitlines()
                    if path.strip()
                ]
            changed = self._git("diff", "--name-only", "--no-renames", "--diff-filter=DMT", f"{base}...HEAD", "--", RECORDS)
            errors += [f"{path}: an existing record was removed or changed" for path in changed.splitlines()]
            added = self._git("diff", "--name-only", "--no-renames", "--diff-filter=A", f"{base}...HEAD", "--", RECORDS)
            for rid in (Path(path).stem for path in added.splitlines()):
                for item in records.get(rid, {}).get("evidence", []):
                    if not item["ref"].startswith("https://") and not self._commit_exists(item["ref"]):
                        errors.append(f"{rid}: commit {item['ref']} does not exist")
        return errors

    def _git(self, *args: str) -> str:
        return subprocess.run(["git", *args], cwd=self.root, check=True, capture_output=True, text=True).stdout

    def _commit_exists(self, ref: str) -> bool:
        return subprocess.run(["git", "cat-file", "-e", f"{ref}^{{commit}}"], cwd=self.root, capture_output=True).returncode == 0

    def claimed_elsewhere(self, topic: str) -> list[str]:
        """Other branches on origin where an agent holds this task."""
        self._git("fetch", "--quiet", "origin", "+refs/heads/*:refs/remotes/origin/*")
        found = []
        for ref in self._git("for-each-ref", "--format=%(refname)", "refs/remotes/origin").split():
            names = self._git("ls-tree", "-r", "--name-only", ref, "--", RECORDS).split()
            theirs = {Path(n).stem: json.loads(self._git("show", f"{ref}:{n}")) for n in names if Path(n).stem.startswith(f"{topic}--")}
            known = {**self.load(), **theirs}
            for rid, r in self.current(known).items():
                if rid in theirs and r["kind"] == "task" and r["value"] == "active":
                    found.append(f"{r['agent']} on {ref.removeprefix('refs/remotes/origin/')}")
        return sorted(set(found))

    def claim(self, topic: str, agent: str, text: str, *, rebuild: bool = True) -> list[str]:
        mine = [(rid, r) for rid, r in self.current(self.load()).items() if r["topic"] == topic]
        others = [who for who in self.claimed_elsewhere(topic) if not who.startswith(f"{agent} ")]
        if others:
            raise Refused(f"{topic} is already claimed by {', '.join(others)}")
        if not text and not mine:
            raise Refused("a new task needs --claim, one sentence on what will be done")
        return self.add([{
            "topic": topic, "kind": "task", "value": "active", "claim": text or mine[0][1]["claim"], "agent": agent,
            "source": mine[0][1]["source"] if mine else "claimed with scripts/knowledge.py",
            "recorded_at": datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ"), "confidence": "high", "evidence": [],
            "depends_on": [], "supersedes": [rid for rid, r in mine if r["agent"] == agent],
        }], rebuild=rebuild)

    def search(self, words: str) -> list[dict]:
        want = set(_plain(words).split())
        scored = []
        for rid, r in self.current(self.load()).items():
            topic, body = set(_plain(r["topic"]).split()), set(_plain(f"{r['value']} {r['claim']}").split())
            score = 2 * len(want & topic) + len(want & body)
            if score:
                scored.append((-score, rid, r))
        return [r for _, _, r in sorted(scored, key=lambda s: s[:2])]


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    sub = parser.add_subparsers(dest="command", required=True)
    add_p = sub.add_parser("add")
    add_p.add_argument("--no-build", action="store_true", help="Write append-only record(s) without modifying STATE.json/MEMORY.md")
    sub.add_parser("build")
    check_p = sub.add_parser("check")
    check_p.add_argument("--base")
    check_p.add_argument("--mode", choices=("main", "pr"), default="main")
    sub.add_parser("search").add_argument("words", nargs="+")
    claim = sub.add_parser("claim")
    claim.add_argument("topic")
    claim.add_argument("--agent", required=True, choices=AGENTS)
    claim.add_argument("--claim", default="")
    claim.add_argument("--no-build", action="store_true", help="Claim without modifying STATE.json/MEMORY.md")
    args = parser.parse_args(argv)
    store = Store(Path(__file__).resolve().parent.parent)
    try:
        if args.command == "add":
            data = json.load(sys.stdin)
            print("\n".join(store.add(data if isinstance(data, list) else [data], rebuild=not args.no_build)))
        elif args.command == "claim":
            print("\n".join(store.claim(args.topic, args.agent, args.claim, rebuild=not args.no_build)))
        elif args.command == "search":
            for r in store.search(" ".join(args.words)):
                print(f"{r['topic']} = {r['value']} ({r['agent']}): {r['claim']}")
        elif args.command == "build":
            store.build()
        else:
            errors = store.check(args.base, mode=args.mode)
            if errors:
                print("Shared memory check FAILED:", *errors, sep="\n  - ", file=sys.stderr)
                return 1
            state = store.state()
            print(f"OK: state {state['state_id']}, {len(state['topics'])} topics, {state['counts']}")
    except (Refused, json.JSONDecodeError) as exc:
        print(f"Refused: {exc}", file=sys.stderr)
        return 1
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
