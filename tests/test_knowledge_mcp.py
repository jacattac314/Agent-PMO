"""The MCP server gives agents the same records, rules and trust levels as scripts/knowledge.py."""
from __future__ import annotations

import json
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path

SCRIPT = Path(__file__).resolve().parent.parent / "scripts" / "knowledge_mcp.py"
FINDING = {"topic": "hub.port", "kind": "fact", "value": "8765", "claim": "The hub listens on port 8765.", "source": "docs", "confidence": "high"}
PROOF = [{"check": "curl the port", "result": "200", "ref": "https://example.com/run"}]


class McpTests(unittest.TestCase):
    def setUp(self) -> None:
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.root = Path(tmp.name) / "repo"
        remote = Path(tmp.name) / "remote.git"
        subprocess.run(["git", "init", "-q", "--bare", str(remote)], check=True)
        subprocess.run(["git", "init", "-q", str(self.root)], check=True)
        subprocess.run(["git", "remote", "add", "origin", str(remote)], cwd=self.root, check=True)

    def talk(self, agent: str, *lines: object) -> list[dict]:
        """Send lines to a real server process and return its replies."""
        raw = b"\n".join(x if isinstance(x, bytes) else json.dumps(x).encode() for x in lines) + b"\n"
        proc = subprocess.run([sys.executable, str(SCRIPT), "--agent", agent, "--root", str(self.root)], input=raw, capture_output=True, timeout=30)
        self.assertEqual(proc.returncode, 0, proc.stderr.decode())
        return [json.loads(line) for line in proc.stdout.splitlines()]

    def call(self, who: str, tool: str, **arguments: object) -> tuple[bool, str]:
        reply = self.talk(who, {"jsonrpc": "2.0", "id": 1, "method": "tools/call", "params": {"name": tool, "arguments": arguments}})[0]
        return not reply["result"].get("isError", False), reply["result"]["content"][0]["text"]

    def test_a_client_can_connect_and_list_the_tools(self) -> None:
        hello, tools = self.talk("claude", {"jsonrpc": "2.0", "id": 1, "method": "initialize", "params": {"protocolVersion": "2025-06-18"}},
                                 {"jsonrpc": "2.0", "method": "notifications/initialized"}, {"jsonrpc": "2.0", "id": 2, "method": "tools/list"})
        self.assertEqual(hello["result"]["protocolVersion"], "2025-06-18")
        self.assertEqual({t["name"] for t in tools["result"]["tools"]},
                         {"knowledge_state", "knowledge_search", "knowledge_history", "knowledge_graph", "knowledge_record", "task_claim"})
        read_only = {t["name"] for t in tools["result"]["tools"] if t["annotations"]["readOnlyHint"]}
        self.assertEqual(read_only, {"knowledge_state", "knowledge_search", "knowledge_history", "knowledge_graph"})

    def test_what_one_agent_records_the_others_read_with_the_same_state_id(self) -> None:
        self.assertTrue(self.call("claude", "knowledge_record", **FINDING)[0])
        views = {self.call(agent, "knowledge_state")[1] for agent in ("claude", "gemini", "chatgpt")}
        self.assertEqual(len(views), 1)
        self.assertIn("hub.port", views.pop())
        self.assertIn("8765", self.call("gemini", "knowledge_search", words="hub port")[1])

    def test_trust_comes_from_evidence_and_nobody_can_set_it(self) -> None:
        self.assertFalse(self.call("claude", "knowledge_record", **FINDING, status="verified")[0])
        self.call("claude", "knowledge_record", **FINDING, evidence=PROOF)
        self.assertIn("(tested)", self.call("claude", "knowledge_state")[1])
        self.call("gemini", "knowledge_record", **FINDING)
        self.assertIn("(tested)", self.call("claude", "knowledge_state")[1], "agreeing without evidence changes nothing")
        old = json.loads(self.call("gemini", "knowledge_history", topic="hub.port")[1])
        mine = next(rid for rid, r in old.items() if r["agent"] == "gemini")
        self.call("gemini", "knowledge_record", **FINDING, evidence=PROOF, supersedes=[mine])
        self.assertIn("(verified)", self.call("claude", "knowledge_state")[1])

    def test_an_agent_cannot_write_as_another_agent_or_choose_the_time(self) -> None:
        self.assertFalse(self.call("claude", "knowledge_record", **FINDING, agent="gemini")[0])
        self.assertFalse(self.call("claude", "knowledge_record", **FINDING, recorded_at="2099-01-01T00:00:00Z")[0])
        self.assertEqual(self.call("claude", "knowledge_history", topic="hub.port")[1], "{}")

    def test_a_claimed_task_stays_with_its_owner(self) -> None:
        self.assertTrue(self.call("claude", "task_claim", topic="task.build", claim="Build it.")[0])
        ok, why = self.call("gemini", "task_claim", topic="task.build", claim="Build it.", now="2099-01-01T00:00:00Z")
        self.assertFalse(ok)
        ok, why = self.call("gemini", "task_claim", topic="task.build", claim="Build it.")
        self.assertFalse(ok)
        self.assertIn("already claimed by claude", why)

    def test_private_information_is_refused(self) -> None:
        ok, why = self.call("claude", "knowledge_record", **{**FINDING, "claim": "Ask someone@example.com."})
        self.assertFalse(ok)
        self.assertIn("email", why)

    def test_bad_input_gets_an_error_and_the_server_keeps_running(self) -> None:
        tool = lambda params: {"jsonrpc": "2.0", "id": 5, "method": "tools/call", "params": params}
        record = lambda **change: tool({"name": "knowledge_record", "arguments": {**FINDING, **change}})
        bad = [b"not json", b"\xff\xfe", b"[" * 100_000, b"7", b"[]", b"{}", {"jsonrpc": "2.0", "id": 5}, {"jsonrpc": "2.0", "id": 5, "method": []},
               tool([1]), tool("x"), tool({"name": ["x"]}), tool({"name": "nope"}), tool({"name": "knowledge_search"}),
               tool({"name": "knowledge_search", "arguments": [1]}), tool({"name": "knowledge_search", "arguments": {"words": 3}}),
               tool({"name": "knowledge_history", "arguments": {"topic": {}}}), tool({"name": "task_claim", "arguments": {"topic": None}}),
               record(supersedes=[{}]), record(depends_on=[[1]]), record(evidence="x"), record(evidence=[1]), record(topic="../../x"), record(value="\ud800")]
        replies = self.talk("claude", *bad, {"jsonrpc": "2.0", "id": "last", "method": "ping"})
        self.assertEqual(len(replies), len(bad) + 1)
        for sent, reply in zip(bad, replies):
            self.assertTrue("error" in reply or reply["result"]["isError"], sent)
        self.assertEqual(replies[-1], {"jsonrpc": "2.0", "id": "last", "result": {}})
        self.assertFalse((self.root / "knowledge").exists(), "nothing bad was saved")
        repeat = record()
        first, second = self.talk("claude", repeat, repeat)
        self.assertFalse(first["result"]["isError"])
        self.assertTrue(second["result"]["isError"], "a repeated request is refused, not a crash")


if __name__ == "__main__":
    unittest.main()
