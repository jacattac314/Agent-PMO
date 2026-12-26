"""Tests for SQLite WAL persistence, FTS5 search, redaction, hash-chained audit logs, and telemetry."""

from __future__ import annotations

import sqlite3
import tempfile
import unittest
from pathlib import Path

from hermes.redaction import redact_structure, redact_text
from hermes.storage import HermesStore
from hermes.telemetry import HermesTracer


class StorageAuditTelemetryTests(unittest.TestCase):
    def test_redaction_scrubs_secrets_and_private_paths(self) -> None:
        raw = (
            "Authorization: Bearer supersecret123456789 "
            "key=sk-proj-abc1234567890XYZ token=ghp_1234567890abcdef1234 "
            "path=/Users/jack/Projects/secret and C:\\Users\\jack\\Work\\file.txt"
        )
        cleaned = redact_text(raw)
        self.assertNotIn("supersecret123456789", cleaned)
        self.assertNotIn("sk-proj-abc1234567890XYZ", cleaned)
        self.assertNotIn("ghp_1234567890abcdef1234", cleaned)
        self.assertNotIn("/Users/jack/", cleaned)
        self.assertNotIn("C:\\Users\\jack\\", cleaned)
        self.assertIn("~/Projects/secret", cleaned)

        struct = redact_structure({"prompt": "secret raw prompt", "info": "ok"}, strip_sensitive_keys=True)
        self.assertEqual(struct["prompt"], "[OMITTED]")
        self.assertEqual(struct["info"], "ok")

    def test_fts5_search_messages_and_checklists_with_special_chars(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            store = HermesStore(Path(td) / "hermes.sqlite")
            try:
                store.add_message(role="user", sender="operator", project="Agent-PMO", content="Investigate Tailscale Serve latency on MacBook")
                store.add_message(role="assistant", sender="hermes", project="Other", content="Unrelated note about baking")
                store.add_checklist_item(project="Agent-PMO", title="Wire node_id forwarding to Surface worker", agent="codex")

                hits_msg = store.search("Tailscale latency", scope="messages", project="Agent-PMO")
                self.assertEqual(len(hits_msg["messages"]), 1)
                self.assertIn("Tailscale", hits_msg["messages"][0]["content"])

                hits_chk = store.search("Surface worker", scope="checklists")
                self.assertEqual(len(hits_chk["checklists"]), 1)
                self.assertIn("Surface", hits_chk["checklists"][0]["title"])

                # Arbitrary punctuation / FTS operators must not raise sqlite errors.
                safe = store.search('foo:bar "unclosed (OR NOT) *', scope="all")
                self.assertIn("messages", safe)
                self.assertIn("checklists", safe)
            finally:
                store.close()

    def test_audit_hash_chain_detects_tampering(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            db_path = Path(td) / "audit.sqlite"
            store = HermesStore(db_path)
            try:
                store.append_audit(event_type="job_created", actor="operator", project="Agent-PMO", details={"raw_prompt": "hidden", "ok": True})
                store.append_audit(event_type="approval_decided", actor="operator", project="Agent-PMO", details={"decision": "approved"})
                ok, count, errs = store.verify_audit_chain()
                self.assertTrue(ok)
                self.assertEqual(count, 2)
                self.assertEqual(errs, [])

                # Sensitive key omitted from stored audit details
                entries = store.list_audit()
                self.assertEqual(entries[0]["details"]["raw_prompt"], "[OMITTED]")

                # Tamper directly with SQLite row 1 -> chain verification must fail.
                raw_conn = sqlite3.connect(str(db_path))
                raw_conn.execute("UPDATE audit_log SET actor='attacker' WHERE seq=1")
                raw_conn.commit()
                raw_conn.close()

                ok2, _, errs2 = store.verify_audit_chain()
                self.assertFalse(ok2)
                self.assertTrue(any("tampered" in e for e in errs2))
            finally:
                store.close()

    def test_startup_recovery_and_online_backup(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            db_path = Path(td) / "hermes.sqlite"
            backup_path = Path(td) / "backup.sqlite"
            store = HermesStore(db_path)
            job, _ = store.create_or_get_job(
                project="Agent-PMO",
                node_id="mac-studio",
                action="run_tests",
                payload={"cmd": "pytest"},
                sensitive=False,
                state="running",
            )
            store.backup_to(backup_path)
            store.close()

            # Simulate restart after crash: running job becomes interrupted, never replayed.
            restarted = HermesStore(db_path)
            try:
                rec = restarted.recover_on_startup()
                self.assertEqual(rec["interrupted_jobs"], 1)
                self.assertEqual(restarted.get_job(job["job_id"])["state"], "interrupted")
            finally:
                restarted.close()

            # Verify online backup is readable and consistent.
            restored = HermesStore(backup_path)
            try:
                self.assertIsNotNone(restored.get_job(job["job_id"]))
            finally:
                restored.close()

    def test_telemetry_spans_metrics_and_redaction(self) -> None:
        store = HermesStore(":memory:")
        try:
            tracer = HermesTracer(store)
            with tracer.span("agent_execute", agent="claude", project="Agent-PMO", attributes={"prompt": "secret", "k": "v"}) as s:
                s.exit_code = 0
            with tracer.span("agent_execute", agent="gemini", project="Agent-PMO") as s:
                s.exit_code = 0
                s.failover_from = "claude"
            traces = store.list_traces()
            self.assertEqual(len(traces), 2)
            for tr in traces:
                if "prompt" in tr["attributes"]:
                    self.assertEqual(tr["attributes"]["prompt"], "[OMITTED]")
            metrics = tracer.summarize_metrics()
            self.assertEqual(metrics["span_count"], 2)
            self.assertEqual(metrics["failovers"], 1)
            self.assertEqual(metrics["exit_codes"]["0"], 2)
        finally:
            store.close()


if __name__ == "__main__":
    unittest.main()
