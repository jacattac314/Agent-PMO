import json
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path

from assurance.knowledge_mcp import KnowledgeMCPServer


class KnowledgeMCPServerTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.db_path = Path(self.tmp.name) / "mcp_knowledge.db"
        self.server = KnowledgeMCPServer(self.db_path)

    def tearDown(self):
        self.server.close()
        self.tmp.cleanup()

    def test_initialize_ping_and_tools_list(self):
        init_resp = self.server.handle_request({"jsonrpc": "2.0", "id": 1, "method": "initialize", "params": {}})
        self.assertEqual(init_resp["result"]["serverInfo"]["name"], "hermes-shared-knowledge")

        ping_resp = self.server.handle_request({"jsonrpc": "2.0", "id": 2, "method": "ping"})
        self.assertEqual(ping_resp["result"], {})

        tools_resp = self.server.handle_request({"jsonrpc": "2.0", "id": 3, "method": "tools/list"})
        tool_names = {t["name"] for t in tools_resp["result"]["tools"]}
        self.assertTrue(
            {
                "knowledge_record",
                "knowledge_search",
                "knowledge_contradictions",
                "knowledge_state",
                "task_claim",
                "task_release",
                "checkpoint_save",
                "checkpoint_latest",
                "proposal_submit",
                "session_reveal",
                "proposal_evaluate",
                "proposal_score",
                "handoff_publish",
                "handoff_list",
            }.issubset(tool_names)
        )

    def test_end_to_end_multi_agent_mcp_flow(self):
        # Gemini records a verified fact
        rec_resp = self.server.handle_request({
            "jsonrpc": "2.0",
            "id": 10,
            "method": "tools/call",
            "params": {
                "name": "knowledge_record",
                "arguments": {
                    "record_id": "K-MCP-01",
                    "topic_key": "hermes.ci.hygiene",
                    "kind": "evidence",
                    "claim": "scripts/check_repo_hygiene.py passes on PR #3.",
                    "source": "scripts/check_repo_hygiene.py",
                    "contributing_agent": "gemini",
                    "timestamp": "2026-12-25T15:30:00Z",
                    "confidence": 1.0,
                    "verification_status": "verified",
                },
            },
        })
        self.assertFalse(rec_resp["result"]["isError"])
        self.assertTrue(rec_resp["result"]["structuredContent"]["created"])

        # Claude queries the same MCP service and retrieves identical project state
        search_resp = self.server.handle_request({
            "jsonrpc": "2.0",
            "id": 11,
            "method": "tools/call",
            "params": {
                "name": "knowledge_search",
                "arguments": {"query": "hygiene passes"},
            },
        })
        self.assertFalse(search_resp["result"]["isError"])
        self.assertEqual(search_resp["result"]["structuredContent"][0]["record"]["record_id"], "K-MCP-01")

        # Claim task via MCP, then verify second agent receives conflict error
        claim1 = self.server.handle_request({
            "jsonrpc": "2.0",
            "id": 12,
            "method": "tools/call",
            "params": {
                "name": "task_claim",
                "arguments": {
                    "task_id": "T-MCP-01",
                    "owner_agent": "claude",
                    "acceptance_criteria": ["Independent review complete"],
                    "timestamp": "2026-12-25T15:31:00Z",
                },
            },
        })
        self.assertFalse(claim1["result"]["isError"])

        claim2 = self.server.handle_request({
            "jsonrpc": "2.0",
            "id": 13,
            "method": "tools/call",
            "params": {
                "name": "task_claim",
                "arguments": {
                    "task_id": "T-MCP-01",
                    "owner_agent": "chatgpt",
                    "acceptance_criteria": ["Duplicate attempt"],
                    "timestamp": "2026-12-25T15:32:00Z",
                },
            },
        })
        self.assertTrue(claim2["result"]["isError"])
        self.assertIn("actively claimed", claim2["result"]["content"][0]["text"])

    def test_stdio_cli_roundtrip(self):
        requests = "\n".join([
            json.dumps({"jsonrpc": "2.0", "id": 1, "method": "initialize", "params": {}}),
            json.dumps({"jsonrpc": "2.0", "method": "notifications/initialized"}),
            json.dumps({
                "jsonrpc": "2.0",
                "id": 2,
                "method": "tools/call",
                "params": {"name": "knowledge_state", "arguments": {"now": "2026-12-25T15:35:00Z"}},
            }),
        ]) + "\n"
        proc = subprocess.run(
            [sys.executable, "-m", "assurance.knowledge_mcp", "--db", str(self.db_path)],
            input=requests,
            capture_output=True,
            text=True,
            timeout=15,
            check=True,
        )
        lines = [json.loads(line) for line in proc.stdout.strip().splitlines() if line.strip()]
        self.assertEqual(len(lines), 2)
        self.assertEqual(lines[0]["id"], 1)
        self.assertEqual(lines[1]["id"], 2)
        self.assertFalse(lines[1]["result"]["isError"])
        self.assertEqual(lines[1]["result"]["structuredContent"]["open_contradictions_count"], 0)

    def test_invalid_jsonrpc_and_unknown_method(self):
        bad = self.server.handle_request({"id": 99, "method": "ping"})
        self.assertEqual(bad["error"]["code"], -32600)

        missing = self.server.handle_request({"jsonrpc": "2.0", "id": 100, "method": "nonexistent/method"})
        self.assertEqual(missing["error"]["code"], -32601)


if __name__ == "__main__":
    unittest.main()
