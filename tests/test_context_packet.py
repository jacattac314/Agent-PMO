"""Tests for bounded context task packets, `hermes packet` CLI, and repo context hygiene."""
from __future__ import annotations

import json
import subprocess
import tempfile
import unittest
from pathlib import Path

from hermes.cli import main as cli_main
from hermes.kernel.packet import DEFAULT_MAX_PACKET_BYTES, MAX_FAILURE_TAIL_LINES, build_task_packet

REPO_ROOT = Path(__file__).resolve().parent.parent


def _init_git_repo(root: Path) -> str:
    git = lambda *a: subprocess.run(
        ["git", "-c", "user.name=Test", "-c", "user.email=test@example.com", *a],
        cwd=root,
        check=True,
        capture_output=True,
        text=True,
    )
    git("init", "-q", "-b", "main")
    (root / "hermes" / "policy").mkdir(parents=True)
    (root / "hermes" / "policy" / "AGENTS.md").write_text(
        "# Policy Layer\nPure stdlib rules. Allowed imports: hermes.kernel.\n",
        encoding="utf-8",
    )
    (root / "knowledge" / "records").mkdir(parents=True)
    # Add one superseded record and one active matching record + one unrelated record.
    (root / "knowledge" / "records" / "old-policy--claude-1111.json").write_text(
        json.dumps(
            {
                "id": "old-policy--claude-1111",
                "topic": "policy.approval",
                "kind": "decision",
                "value": "old",
                "claim": "Old policy approval rule.",
                "agent": "claude",
                "supersedes": [],
            }
        ),
        encoding="utf-8",
    )
    (root / "knowledge" / "records" / "new-policy--claude-2222.json").write_text(
        json.dumps(
            {
                "id": "new-policy--claude-2222",
                "topic": "policy.approval",
                "kind": "decision",
                "value": "owner-only",
                "claim": "Owner-only merge approval enforced outside the model.",
                "agent": "claude",
                "supersedes": ["old-policy--claude-1111"],
            }
        ),
        encoding="utf-8",
    )
    (root / "knowledge" / "records" / "unrelated--gemini-3333.json").write_text(
        json.dumps(
            {
                "id": "unrelated--gemini-3333",
                "topic": "voice.whisper",
                "kind": "research",
                "value": "candidate",
                "claim": "Whisper transcription latency on Apple Silicon.",
                "agent": "gemini",
                "supersedes": [],
            }
        ),
        encoding="utf-8",
    )
    git("add", ".")
    git("commit", "-qm", "init")
    return git("rev-parse", "HEAD").stdout.strip()


class ContextPacketTests(unittest.TestCase):
    def test_packet_includes_pinned_sha_layer_contract_checks_and_only_matching_active_records(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            repo = Path(tmp)
            head_sha = _init_git_repo(repo)
            pkt = build_task_packet(
                repo_path=repo,
                goal="Harden approval policy check",
                checks=["python3 -m unittest tests.test_policy_eac_security"],
                target_layer="policy",
                allowed_paths=["hermes/policy/", "tests/test_policy_eac_security.py"],
            )
            self.assertEqual(pkt["base_sha"], head_sha)
            self.assertEqual(pkt["target_layer"], "policy")
            self.assertIn("Pure stdlib rules", pkt["layer_contract"])
            self.assertEqual(pkt["checks"], ["python3 -m unittest tests.test_policy_eac_security"])
            topics = [r["topic"] for r in pkt["relevant_records"]]
            self.assertEqual(topics, ["policy.approval"])
            self.assertEqual(pkt["relevant_records"][0]["value"], "owner-only")
            rendered = pkt["markdown"]
            self.assertLessEqual(len(rendered.encode("utf-8")), DEFAULT_MAX_PACKET_BYTES)
            self.assertIn(head_sha, rendered)
            self.assertNotIn("Old policy approval rule", rendered)
            self.assertNotIn("Whisper transcription", rendered)

    def test_retry_context_keeps_only_last_100_lines_and_enforces_hard_byte_ceiling(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            repo = Path(tmp)
            _init_git_repo(repo)
            huge_log = "\n".join(f"line-{i:04d}: " + ("x" * 120) for i in range(1, 250))
            pkt = build_task_packet(
                repo_path=repo,
                goal="Fix failing test",
                checks=["python3 -m unittest tests.test_policy_eac_security"],
                target_layer="policy",
                diff_stat=" hermes/policy/engine.py | 4 ++--",
                failure_output=huge_log,
                max_bytes=2048,
            )
            self.assertLessEqual(len(pkt["markdown"].encode("utf-8")), 2048)
            self.assertTrue(pkt["truncated"])
            self.assertNotIn("line-0001:", pkt["failure_tail"])
            self.assertLessEqual(len(pkt["failure_tail"].splitlines()), MAX_FAILURE_TAIL_LINES)
            self.assertIn("line-0249:", pkt["failure_tail"])

    def test_hermes_packet_cli_emits_bounded_json(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            repo = Path(tmp)
            head_sha = _init_git_repo(repo)
            from io import StringIO
            from unittest.mock import patch

            buf = StringIO()
            with patch("sys.stdout", buf):
                rc = cli_main(
                    [
                        "packet",
                        "Harden approval policy check",
                        "--repo",
                        str(repo),
                        "--layer",
                        "policy",
                        "--check",
                        "python3 -m unittest tests.test_policy_eac_security",
                        "--max-bytes",
                        "4096",
                        "--json",
                    ]
                )
            self.assertEqual(rc, 0)
            payload = json.loads(buf.getvalue())
            self.assertEqual(payload["base_sha"], head_sha)
            self.assertLessEqual(payload["bytes"], 4096)

    def test_repo_context_hygiene_invariants_hold(self) -> None:
        agents_md = (REPO_ROOT / "AGENTS.md").read_text(encoding="utf-8")
        self.assertLessEqual(len(agents_md.encode("utf-8")), 4096, "Root AGENTS.md must stay <= 4 KB")
        self.assertNotIn("Read [STATE.json]", agents_md)
        self.assertNotIn("memory-sync.yml", agents_md)
        self.assertFalse(
            (REPO_ROOT / ".github" / "workflows" / "memory-sync.yml").exists(),
            "memory-sync.yml must not exist (bypasses owner-only merge approval)",
        )
        for ignore_name in (".claudeignore", ".geminiignore"):
            path = REPO_ROOT / ignore_name
            self.assertTrue(path.is_file(), f"Missing {ignore_name}")
            content = path.read_text(encoding="utf-8")
            for quarantined in ("archive/hermes_v2_snapshot/", "docs/showcase/", "STATE.json", "MEMORY.md", "knowledge/records/"):
                self.assertIn(quarantined, content, f"{ignore_name} must quarantine {quarantined}")


if __name__ == "__main__":
    unittest.main()
