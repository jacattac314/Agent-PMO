"""Vendor-neutral MCP-compatible JSON-RPC 2.0 server for Hermes Shared Knowledge.

Zero external dependencies (Python 3.12+ standard library).
Usable in-process via `KnowledgeMCPServer(db_path).handle_request(payload)` or
over stdio for Claude, Gemini/Antigravity, and ChatGPT/Codex MCP clients:

    python3 -m assurance.knowledge_mcp --db /path/to/hermes_knowledge.db
"""

from __future__ import annotations

import argparse
import json
import sys
from pathlib import Path
from typing import Any

from assurance.knowledge_store import ConflictError, KnowledgeStore

PROTOCOL_VERSION = "2024-11-05"
SERVER_INFO = {"name": "hermes-shared-knowledge", "version": "0.1.0"}

TOOL_DEFINITIONS: list[dict[str, Any]] = [
    {
        "name": "knowledge_record",
        "description": "Record structured project knowledge with provenance, deduplication, and automatic contradiction detection.",
        "inputSchema": {
            "type": "object",
            "properties": {
                "topic_key": {"type": "string"},
                "kind": {"type": "string"},
                "claim": {"type": "string"},
                "source": {"type": "string"},
                "contributing_agent": {"type": "string"},
                "timestamp": {"type": "string"},
                "confidence": {"type": "number"},
                "verification_status": {"type": "string"},
                "dependencies": {"type": "array", "items": {"type": "string"}},
                "evidence": {"type": "array", "items": {"type": "object"}},
                "record_id": {"type": "string"},
                "reevaluate_after": {"type": "string"},
            },
            "required": [
                "topic_key",
                "kind",
                "claim",
                "source",
                "contributing_agent",
                "timestamp",
                "confidence",
                "verification_status",
            ],
        },
    },
    {
        "name": "knowledge_search",
        "description": "Search shared knowledge using exact filters, SQLite FTS5, and semantic similarity.",
        "inputSchema": {
            "type": "object",
            "properties": {
                "query": {"type": "string"},
                "topic_key": {"type": "string"},
                "kind": {"type": "string"},
                "verification_status": {"type": "string"},
                "contributing_agent": {"type": "string"},
                "limit": {"type": "integer"},
            },
        },
    },
    {
        "name": "knowledge_contradictions",
        "description": "List detected contradictions (open or all) preserved in the knowledge store.",
        "inputSchema": {
            "type": "object",
            "properties": {"status": {"type": "string"}},
        },
    },
    {
        "name": "knowledge_resolve_contradiction",
        "description": "Resolve a contradiction using verified evidence while preserving both claims.",
        "inputSchema": {
            "type": "object",
            "properties": {
                "contradiction_id": {"type": "string"},
                "winning_record_id": {"type": "string"},
                "resolver_agent": {"type": "string"},
                "evidence_ref": {"type": "string"},
                "resolution_note": {"type": "string"},
                "timestamp": {"type": "string"},
            },
            "required": [
                "contradiction_id",
                "winning_record_id",
                "resolver_agent",
                "evidence_ref",
                "resolution_note",
                "timestamp",
            ],
        },
    },
    {
        "name": "knowledge_state",
        "description": "Return the canonical verified state snapshot (counts, open contradictions, active tasks, handoffs, reevaluation queue).",
        "inputSchema": {
            "type": "object",
            "properties": {"now": {"type": "string"}},
        },
    },
    {
        "name": "knowledge_reevaluate",
        "description": "List knowledge records due for reevaluation.",
        "inputSchema": {
            "type": "object",
            "properties": {"now": {"type": "string"}},
        },
    },
    {
        "name": "task_claim",
        "description": "Atomically claim a task lease to prevent duplicate active work across agents.",
        "inputSchema": {
            "type": "object",
            "properties": {
                "task_id": {"type": "string"},
                "owner_agent": {"type": "string"},
                "acceptance_criteria": {"type": "array", "items": {"type": "string"}},
                "timestamp": {"type": "string"},
                "lease_seconds": {"type": "integer"},
            },
            "required": ["task_id", "owner_agent", "acceptance_criteria", "timestamp"],
        },
    },
    {
        "name": "task_release",
        "description": "Complete, release, or block an owned task (completed requires evidence_ref).",
        "inputSchema": {
            "type": "object",
            "properties": {
                "task_id": {"type": "string"},
                "owner_agent": {"type": "string"},
                "status": {"type": "string"},
                "timestamp": {"type": "string"},
                "evidence_ref": {"type": "string"},
            },
            "required": ["task_id", "owner_agent", "status", "timestamp"],
        },
    },
    {
        "name": "checkpoint_save",
        "description": "Persist a resumable checkpoint for a task.",
        "inputSchema": {
            "type": "object",
            "properties": {
                "task_id": {"type": "string"},
                "agent": {"type": "string"},
                "step": {"type": "string"},
                "state": {"type": "object"},
                "timestamp": {"type": "string"},
                "commit_sha": {"type": "string"},
            },
            "required": ["task_id", "agent", "step", "state", "timestamp"],
        },
    },
    {
        "name": "checkpoint_latest",
        "description": "Retrieve the latest persisted checkpoint for a task.",
        "inputSchema": {
            "type": "object",
            "properties": {"task_id": {"type": "string"}},
            "required": ["task_id"],
        },
    },
    {
        "name": "proposal_submit",
        "description": "Submit a blind independent EAC proposal (auto-creates session if missing when topic_key is supplied).",
        "inputSchema": {
            "type": "object",
            "properties": {
                "session_id": {"type": "string"},
                "topic_key": {"type": "string"},
                "author_agent": {"type": "string"},
                "title": {"type": "string"},
                "plan": {"type": "string"},
                "evidence": {"type": "array", "items": {"type": "object"}},
                "timestamp": {"type": "string"},
            },
            "required": ["session_id", "author_agent", "title", "plan", "timestamp"],
        },
    },
    {
        "name": "session_reveal",
        "description": "Reveal a blind EAC proposal session so independent adversarial review can begin.",
        "inputSchema": {
            "type": "object",
            "properties": {
                "session_id": {"type": "string"},
                "timestamp": {"type": "string"},
            },
            "required": ["session_id", "timestamp"],
        },
    },
    {
        "name": "proposal_evaluate",
        "description": "Submit an independent adversarial evaluation (rejects self-review).",
        "inputSchema": {
            "type": "object",
            "properties": {
                "proposal_id": {"type": "string"},
                "evaluator_agent": {"type": "string"},
                "verdict": {"type": "string"},
                "findings": {"type": "array", "items": {"type": "string"}},
                "evidence": {"type": "array", "items": {"type": "object"}},
                "timestamp": {"type": "string"},
            },
            "required": ["proposal_id", "evaluator_agent", "verdict", "findings", "timestamp"],
        },
    },
    {
        "name": "proposal_score",
        "description": "Deterministically score a proposal from verified evidence and independent evaluations.",
        "inputSchema": {
            "type": "object",
            "properties": {"proposal_id": {"type": "string"}},
            "required": ["proposal_id"],
        },
    },
    {
        "name": "handoff_publish",
        "description": "Publish a structured agent handoff.",
        "inputSchema": {
            "type": "object",
            "properties": {
                "from_agent": {"type": "string"},
                "to_agent": {"type": "string"},
                "task_id": {"type": "string"},
                "summary": {"type": "string"},
                "next_action": {"type": "string"},
                "blockers": {"type": "array", "items": {"type": "string"}},
                "evidence_refs": {"type": "array", "items": {"type": "string"}},
                "timestamp": {"type": "string"},
            },
            "required": ["from_agent", "to_agent", "task_id", "summary", "next_action", "timestamp"],
        },
    },
    {
        "name": "knowledge_history",
        "description": "Retrieve full preserved version history for a knowledge record.",
        "inputSchema": {
            "type": "object",
            "properties": {"record_id": {"type": "string"}},
            "required": ["record_id"],
        },
    },
    {
        "name": "proposal_list",
        "description": "List visible proposals for a session (blind-isolated before reveal).",
        "inputSchema": {
            "type": "object",
            "properties": {
                "session_id": {"type": "string"},
                "requesting_agent": {"type": "string"},
            },
            "required": ["session_id", "requesting_agent"],
        },
    },
    {
        "name": "handoff_list",
        "description": "List open or filtered agent handoffs.",
        "inputSchema": {
            "type": "object",
            "properties": {
                "to_agent": {"type": "string"},
                "status": {"type": "string"},
            },
        },
    },
]


class KnowledgeMCPServer:
    """Stateless JSON-RPC 2.0 dispatcher over a durable SQLite KnowledgeStore."""

    def __init__(self, db_path: str | Path) -> None:
        self.store = KnowledgeStore(db_path)

    def close(self) -> None:
        self.store.close()

    def _call_tool(self, name: str, args: dict[str, Any]) -> Any:
        if not isinstance(args, dict):
            raise ValueError("tool arguments must be an object")

        if name == "knowledge_record":
            return self.store.add_record(**args)
        if name == "knowledge_history":
            return self.store.get_history(args["record_id"])
        if name == "knowledge_search":
            return self.store.search(**args)
        if name == "knowledge_contradictions":
            return self.store.list_contradictions(status=args.get("status"))
        if name == "knowledge_resolve_contradiction":
            return self.store.resolve_contradiction(**args)
        if name == "knowledge_state":
            return self.store.export_state_snapshot(now=args.get("now"))
        if name == "knowledge_reevaluate":
            return self.store.due_for_reevaluation(now=args.get("now"))
        if name == "task_claim":
            return self.store.claim_task(**args)
        if name == "task_release":
            return self.store.release_task(**args)
        if name == "checkpoint_save":
            return self.store.save_checkpoint(**args)
        if name == "checkpoint_latest":
            return self.store.latest_checkpoint(args["task_id"])
        if name == "proposal_submit":
            topic_key = args.pop("topic_key", None)
            if topic_key is not None:
                exists = self.store.db.execute(
                    "SELECT 1 FROM eac_sessions WHERE session_id = ?", (args.get("session_id"),)
                ).fetchone()
                if exists is None:
                    self.store.create_session(
                        session_id=args["session_id"],
                        topic_key=topic_key,
                        timestamp=args["timestamp"],
                    )
            return self.store.submit_proposal(**args)
        if name == "session_reveal":
            return self.store.reveal_session(**args)
        if name == "proposal_evaluate":
            return self.store.submit_evaluation(**args)
        if name == "proposal_score":
            return self.store.score_proposal(args["proposal_id"])
        if name == "proposal_list":
            return self.store.list_proposals(**args)
        if name == "handoff_publish":
            return self.store.publish_handoff(**args)
        if name == "handoff_list":
            return self.store.list_handoffs(to_agent=args.get("to_agent"), status=args.get("status"))
        raise KeyError(f"unknown tool: {name}")

    def handle_request(self, request: dict[str, Any]) -> dict[str, Any] | None:
        if not isinstance(request, dict) or request.get("jsonrpc") != "2.0":
            return {
                "jsonrpc": "2.0",
                "id": request.get("id") if isinstance(request, dict) else None,
                "error": {"code": -32600, "message": "Invalid JSON-RPC 2.0 request"},
            }

        req_id = request.get("id")
        method = request.get("method")
        params = request.get("params") or {}

        if method == "notifications/initialized":
            return None

        if method == "initialize":
            return {
                "jsonrpc": "2.0",
                "id": req_id,
                "result": {
                    "protocolVersion": PROTOCOL_VERSION,
                    "capabilities": {"tools": {}},
                    "serverInfo": SERVER_INFO,
                },
            }

        if method == "ping":
            return {"jsonrpc": "2.0", "id": req_id, "result": {}}

        if method == "tools/list":
            return {"jsonrpc": "2.0", "id": req_id, "result": {"tools": TOOL_DEFINITIONS}}

        if method == "tools/call":
            tool_name = params.get("name")
            arguments = dict(params.get("arguments") or {})
            try:
                data = self._call_tool(tool_name, arguments)
                return {
                    "jsonrpc": "2.0",
                    "id": req_id,
                    "result": {
                        "content": [{"type": "text", "text": json.dumps(data, sort_keys=True)}],
                        "structuredContent": data,
                        "isError": False,
                    },
                }
            except (ValueError, KeyError, RuntimeError, TypeError, ConflictError) as exc:
                return {
                    "jsonrpc": "2.0",
                    "id": req_id,
                    "result": {
                        "content": [{"type": "text", "text": str(exc)}],
                        "isError": True,
                    },
                }

        return {
            "jsonrpc": "2.0",
            "id": req_id,
            "error": {"code": -32601, "message": f"Method not found: {method}"},
        }


def serve_stdio(db_path: str | Path) -> int:
    server = KnowledgeMCPServer(db_path)
    try:
        for raw_line in sys.stdin:
            line = raw_line.strip()
            if not line:
                continue
            try:
                payload = json.loads(line)
            except json.JSONDecodeError:
                resp: dict[str, Any] | None = {
                    "jsonrpc": "2.0",
                    "id": None,
                    "error": {"code": -32700, "message": "Parse error"},
                }
            else:
                resp = server.handle_request(payload)
            if resp is not None:
                sys.stdout.write(json.dumps(resp, sort_keys=True) + "\n")
                sys.stdout.flush()
    finally:
        server.close()
    return 0


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description="Hermes Shared Knowledge MCP stdio server")
    parser.add_argument("--db", required=True, help="Path to SQLite knowledge database")
    args = parser.parse_args(argv)
    return serve_stdio(args.db)


if __name__ == "__main__":
    raise SystemExit(main())
