#!/usr/bin/env python3
"""MCP server for the shared project memory, so agents can use it as tools. See AGENTS.md.

It reads and writes the same files as knowledge.py, with the same rules. The agent's name is fixed when the server
starts and the server sets the time, so neither can be chosen in a request. Based on Gemini's server in PR 3.

  python3 scripts/knowledge_mcp.py --agent claude
"""

from __future__ import annotations

import argparse
import json
import subprocess
import sys
from datetime import datetime, timezone
from pathlib import Path

sys.path.insert(0, str(Path(__file__).parent))
sys.path.append(str(Path(__file__).resolve().parent.parent))  # for hermes
from knowledge import AGENTS, KINDS, Refused, Store  # noqa: E402

TEXT = {"type": "string"}
NAMES = {"type": "array", "items": TEXT}
PROOF = {"type": "object", "properties": {"check": TEXT, "result": TEXT, "ref": TEXT}, "required": ["check", "result", "ref"]}
TOOLS = {
    "knowledge_state": ("Read the shared project memory. Agents that see the same state_id see the same memory.", {}, []),
    "knowledge_search": ("Find findings, decisions and tasks by word.", {"words": TEXT}, ["words"]),
    "knowledge_history": ("Read every record on one topic, including replaced ones.", {"topic": TEXT}, ["topic"]),
    "knowledge_graph": (
        "Ask how findings, files, commits, pull requests and runs are connected. impact: what depends on a thing. why: its proof. "
        "show: its links. path: how two things are related. summary: what there is.",
        {"question": {"type": "string", "enum": ["summary", "show", "impact", "why", "path"]}, "thing": TEXT, "other": TEXT}, ["question"]),
    "knowledge_record": (
        "Save one finding. Trust comes from evidence you gathered yourself. Commit the new files afterwards.",
        {"topic": TEXT, "kind": {"type": "string", "enum": list(KINDS)}, "value": TEXT, "claim": TEXT, "source": TEXT,
         "confidence": {"type": "string", "enum": ["low", "medium", "high"]}, "evidence": {"type": "array", "items": PROOF},
         "depends_on": NAMES, "supersedes": NAMES},
        ["topic", "kind", "value", "claim", "source", "confidence"]),
    # Reads Git on GitHub, so it is the one tool that leaves this machine.
    "task_claim": ("Take a task, unless another agent holds it on any branch. Commit and push the claim.", {"topic": TEXT, "claim": TEXT}, ["topic"]),
}
WRITES = ("knowledge_record", "task_claim")


def hints(name: str) -> dict:
    """Clients use these to decide what to ask the owner about. Records are only ever added, never changed."""
    return {"readOnlyHint": name not in WRITES, "destructiveHint": False, "openWorldHint": name == "task_claim"}


def call(store: Store, agent: str, name: str, args: dict) -> str:
    _, properties, required = TOOLS[name]
    if set(args) - set(properties) or set(required) - set(args):
        raise Refused(f"{name} takes {', '.join(properties) or 'no arguments'}")
    if not all(isinstance(value, str) for key, value in args.items() if properties[key]["type"] == "string"):
        raise Refused("topic, words and other text must be strings")
    if name == "knowledge_state":
        state = store.state()
        lines = [f"state_id {state['state_id']}, latest record {state['as_of']}"]
        for topic, t in state["topics"].items():
            for p in t.get("positions", [t]):
                lines.append(f"{topic} = {p['value']} ({t['status']}) [{', '.join(sorted(set(p['agents'])))}] {p['claim']}")
        return "\n".join(lines)
    if name == "knowledge_search":
        return json.dumps(store.search(args["words"]), indent=2, ensure_ascii=False)
    if name == "knowledge_history":
        found = {rid: r for rid, r in store.load().items() if r["topic"] == args["topic"]}
        return json.dumps(found, indent=2, ensure_ascii=False)
    if name == "knowledge_graph":
        from hermes.cli.graph_cmd import ask, open_graph  # only when asked, so the other tools work without it
        try:
            return ask(open_graph(store.root), **args)[0]
        except (ValueError, LookupError) as exc:
            raise Refused(str(exc)) from None
    if name == "task_claim":
        return "Claimed as " + store.claim(args["topic"], agent, args.get("claim", ""))[0]
    now = datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")
    record = {"evidence": [], "depends_on": [], "supersedes": [], **args, "agent": agent, "recorded_at": now}
    return "Saved as " + store.add([record])[0]


def answer(store: Store, agent: str, raw: bytes) -> dict | None:
    try:
        request = json.loads(raw)
    except (ValueError, RecursionError):
        return {"id": None, "error": {"code": -32700, "message": "Not valid JSON"}}
    if not isinstance(request, dict) or not isinstance(request.get("method"), str):
        return {"id": request.get("id") if isinstance(request, dict) else None, "error": {"code": -32600, "message": "Not a JSON-RPC request"}}
    if "id" not in request:
        return None  # a notification
    rid, method, params = request["id"], request["method"], request.get("params") or {}
    if not isinstance(params, dict):
        return {"id": rid, "error": {"code": -32602, "message": "params must be an object"}}
    if method == "initialize":
        return {"id": rid, "result": {"protocolVersion": params.get("protocolVersion") or "2025-06-18", "capabilities": {"tools": {}},
                                      "serverInfo": {"name": "project-memory", "version": "1"}}}
    if method == "ping":
        return {"id": rid, "result": {}}
    if method == "tools/list":
        return {"id": rid, "result": {"tools": [
            {"name": name, "description": about, "annotations": hints(name), "inputSchema": {"type": "object", "properties": properties, "required": required, "additionalProperties": False}}
            for name, (about, properties, required) in TOOLS.items()]}}
    if method != "tools/call":
        return {"id": rid, "error": {"code": -32601, "message": f"Unknown method: {method}"}}
    name, args = params.get("name"), params.get("arguments") or {}
    if not isinstance(name, str) or name not in TOOLS or not isinstance(args, dict):
        return {"id": rid, "error": {"code": -32602, "message": f"name must be one of: {', '.join(TOOLS)}, and arguments must be an object"}}
    try:
        text, failed = call(store, agent, name, args), False
    except Refused as exc:
        text, failed = f"Refused: {exc}", True
    except subprocess.CalledProcessError as exc:
        text, failed = f"Git failed: {exc.stderr}", True
    except Exception as exc:  # noqa: BLE001 - one bad request must not stop the server
        text, failed = f"Failed: {type(exc).__name__}: {exc}", True
    return {"id": rid, "result": {"content": [{"type": "text", "text": text}], "isError": failed}}


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    parser.add_argument("--agent", required=True, choices=AGENTS)
    parser.add_argument("--root", type=Path, default=Path(__file__).resolve().parent.parent)
    args = parser.parse_args()
    for line in sys.stdin.buffer:
        if line.strip():
            reply = answer(Store(args.root), args.agent, line)
            if reply is not None:
                sys.stdout.write(json.dumps({"jsonrpc": "2.0", **reply}) + "\n")
                sys.stdout.flush()
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
