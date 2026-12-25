import tempfile
import unittest
from pathlib import Path

from assurance.knowledge_store import ConflictError, KnowledgeStore


class KnowledgeStoreTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.db_path = Path(self.tmp.name) / "hermes_knowledge.db"
        self.store = KnowledgeStore(self.db_path)

    def tearDown(self):
        self.store.close()
        self.tmp.cleanup()

    def _base_record(self, **overrides):
        rec = dict(
            topic_key="hermes.run_ledger",
            kind="decision",
            claim="assurance/run_ledger.py in PR #6 is the single canonical run ledger.",
            source="docs/architecture/WORKFORCE-AND-EXECUTION-ROADMAP.md",
            contributing_agent="gemini",
            timestamp="2026-12-25T15:00:00Z",
            confidence=0.95,
            verification_status="verified",
            dependencies=[],
            evidence=[
                {
                    "kind": "git_commit",
                    "ref": "20c0d15",
                    "summary": "PR #3 explicitly records owner decision to supersede run_history.py",
                    "verified": True,
                }
            ],
        )
        rec.update(overrides)
        return rec

    def test_persistence_across_restart(self):
        res = self.store.add_record(**self._base_record(record_id="K-LEDGER-01"))
        self.assertTrue(res["created"])
        self.store.close()

        self.store = KnowledgeStore(self.db_path)
        loaded = self.store.get_record("K-LEDGER-01")
        self.assertIsNotNone(loaded)
        self.assertEqual(loaded["topic_key"], "hermes.run_ledger")
        self.assertEqual(loaded["version"], 1)
        self.assertEqual(loaded["evidence"][0]["ref"], "20c0d15")

    def test_deduplication_and_version_history_preservation(self):
        first = self.store.add_record(**self._base_record(record_id="K-001"))
        self.assertTrue(first["created"])

        # Whitespace/case-equivalent duplicate from same agent/source is idempotent
        dup = self.store.add_record(
            **self._base_record(
                claim="  assurance/run_ledger.py in PR #6 is the   single canonical run ledger. ",
            )
        )
        self.assertFalse(dup["created"])
        self.assertEqual(dup["duplicate_of"], "K-001")

        # Updating preserves version 1 history instead of overwriting
        v2 = self.store.update_record(
            "K-001",
            claim="assurance/run_ledger.py is canonical and integrated with Hermes hub.",
            contributing_agent="claude",
            timestamp="2026-12-25T16:00:00Z",
            verification_status="locally_tested",
        )
        self.assertEqual(v2["version"], 2)
        history = self.store.get_history("K-001")
        self.assertEqual(len(history), 2)
        self.assertEqual(history[0]["version"], 1)
        self.assertEqual(history[0]["contributing_agent"], "gemini")
        self.assertEqual(history[1]["version"], 2)
        self.assertEqual(history[1]["contributing_agent"], "claude")

    def test_contradiction_detection_and_evidence_resolution(self):
        r1 = self.store.add_record(
            **self._base_record(
                record_id="K-REPO-01",
                topic_key="repo.hermes_v2_visibility",
                claim="hermes_v2 runtime code lives only in a private repository.",
                source="README.md",
                contributing_agent="claude",
            )
        )
        self.assertEqual(r1["contradictions"], [])

        r2 = self.store.add_record(
            **self._base_record(
                record_id="K-REPO-02",
                topic_key="repo.hermes_v2_visibility",
                claim="hermes_v2 partial runtime code is committed on public main branch.",
                source="git:main:9d8c923",
                contributing_agent="gemini",
            )
        )
        self.assertEqual(len(r2["contradictions"]), 1)
        cid = r2["contradictions"][0]["contradiction_id"]

        open_list = self.store.list_contradictions(status="open")
        self.assertEqual(len(open_list), 1)

        resolved = self.store.resolve_contradiction(
            contradiction_id=cid,
            winning_record_id="K-REPO-02",
            resolver_agent="chatgpt",
            evidence_ref="git:main:9d8c923:hermes_v2/app_main.py",
            resolution_note="Verified file presence on main; README.md needs reconciliation.",
            timestamp="2026-12-25T17:00:00Z",
        )
        self.assertEqual(resolved["status"], "resolved")
        self.assertEqual(resolved["winning_record_id"], "K-REPO-02")

        # Both records remain preserved; losing record is marked superseded
        loser = self.store.get_record("K-REPO-01")
        winner = self.store.get_record("K-REPO-02")
        self.assertEqual(loser["verification_status"], "superseded")
        self.assertEqual(loser["superseded_by"], "K-REPO-02")
        self.assertEqual(winner["verification_status"], "verified")

        # Cannot silently overwrite a resolved contradiction
        with self.assertRaises(ConflictError):
            self.store.resolve_contradiction(
                contradiction_id=cid,
                winning_record_id="K-REPO-01",
                resolver_agent="claude",
                evidence_ref="override",
                resolution_note="should fail",
                timestamp="2026-12-25T17:05:00Z",
            )

    def test_exact_fts5_semantic_search_and_sql_injection_safety(self):
        self.store.add_record(
            **self._base_record(
                record_id="K-SEC-01",
                topic_key="security.policy_gate",
                claim="Deterministic policy gate executes outside the model before dispatch.",
                source="adrs/0004-policy-gate-outside-the-model.md",
            )
        )
        self.store.add_record(
            **self._base_record(
                record_id="K-MEM-01",
                topic_key="memory.sqlite_wal",
                claim="SQLite WAL with FTS5 provides durable full-text retrieval across restarts.",
                source="assurance/knowledge_store.py",
            )
        )

        # Exact filter
        exact = self.store.search(topic_key="security.policy_gate")
        self.assertEqual([r["record"]["record_id"] for r in exact], ["K-SEC-01"])

        # FTS5 / semantic retrieval with rephrased / partial terms
        sem = self.store.search(query="policy gating deterministic outside")
        self.assertEqual(sem[0]["record"]["record_id"], "K-SEC-01")

        # Adversarial SQL injection string should not crash or leak rows
        inj = self.store.search(query="'; DROP TABLE knowledge_records; --")
        self.assertIsInstance(inj, list)
        self.assertIsNotNone(self.store.get_record("K-SEC-01"))

    def test_eac_blind_proposals_adversarial_review_and_evidence_precedence(self):
        self.store.create_session(
            session_id="S-01",
            topic_key="shared_memory.design",
            timestamp="2026-12-25T15:00:00Z",
        )
        p_claude = self.store.submit_proposal(
            session_id="S-01",
            author_agent="claude",
            title="Unverified consensus proposal",
            plan="Trust agent summaries without running tests.",
            evidence=[{"kind": "opinion", "ref": "chat:1", "summary": "sounds good", "verified": False}],
            timestamp="2026-12-25T15:01:00Z",
        )
        p_gemini = self.store.submit_proposal(
            session_id="S-01",
            author_agent="gemini",
            title="SQLite WAL + MCP evidence-backed store",
            plan="Use stdlib SQLite WAL + FTS5 + unittest verification.",
            evidence=[{"kind": "unittest", "ref": "tests/test_assurance_knowledge_store.py", "summary": "all tests passed", "verified": True}],
            timestamp="2026-12-25T15:02:00Z",
        )

        # Blind isolation: each agent sees only its own proposal before reveal
        self.assertEqual(
            [p["proposal_id"] for p in self.store.list_proposals(session_id="S-01", requesting_agent="claude")],
            [p_claude["proposal_id"]],
        )
        self.assertEqual(
            [p["proposal_id"] for p in self.store.list_proposals(session_id="S-01", requesting_agent="gemini")],
            [p_gemini["proposal_id"]],
        )

        # Cannot evaluate before reveal
        with self.assertRaises(RuntimeError):
            self.store.submit_evaluation(
                proposal_id=p_gemini["proposal_id"],
                evaluator_agent="chatgpt",
                verdict="support",
                findings=["looks solid"],
                timestamp="2026-12-25T15:03:00Z",
            )

        self.store.reveal_session(session_id="S-01", timestamp="2026-12-25T15:04:00Z")

        # Cannot submit new proposals after reveal
        with self.assertRaises(RuntimeError):
            self.store.submit_proposal(
                session_id="S-01",
                author_agent="chatgpt",
                title="Late proposal",
                plan="Should fail after reveal.",
                timestamp="2026-12-25T15:05:00Z",
            )

        # Self-review is forbidden
        with self.assertRaises(ValueError):
            self.store.submit_evaluation(
                proposal_id=p_gemini["proposal_id"],
                evaluator_agent="gemini",
                verdict="support",
                findings=["self-approving"],
                timestamp="2026-12-25T15:05:00Z",
            )

        # Even if TWO independent agents support an unverified proposal, consensus is NOT proof
        self.store.submit_evaluation(
            proposal_id=p_claude["proposal_id"],
            evaluator_agent="gemini",
            verdict="support",
            findings=["majority vote only"],
            timestamp="2026-12-25T15:06:00Z",
        )
        self.store.submit_evaluation(
            proposal_id=p_claude["proposal_id"],
            evaluator_agent="chatgpt",
            verdict="support",
            findings=["second vote only"],
            timestamp="2026-12-25T15:06:01Z",
        )
        unverified_score = self.store.score_proposal(p_claude["proposal_id"])
        self.assertEqual(unverified_score["decision"], "insufficient_evidence")

        # Pending independent review before any evaluation
        pending_score = self.store.score_proposal(p_gemini["proposal_id"])
        self.assertEqual(pending_score["decision"], "pending_independent_review")

        # Independent support with verified evidence passes
        self.store.submit_evaluation(
            proposal_id=p_gemini["proposal_id"],
            evaluator_agent="chatgpt",
            verdict="support",
            findings=["independently verified tests"],
            evidence=[{"kind": "ci_run", "ref": "gh:run:123", "summary": "CI green", "verified": True}],
            timestamp="2026-12-25T15:07:00Z",
        )
        # Same evaluator cannot ballot-stuff multiple evaluations
        with self.assertRaises(ConflictError):
            self.store.submit_evaluation(
                proposal_id=p_gemini["proposal_id"],
                evaluator_agent="chatgpt",
                verdict="support",
                findings=["duplicate vote"],
                timestamp="2026-12-25T15:07:05Z",
            )
        pass_score = self.store.score_proposal(p_gemini["proposal_id"])
        self.assertEqual(pass_score["decision"], "verified_ready_for_approval")

        # Independent reject with verified counter-evidence overrides support
        self.store.submit_evaluation(
            proposal_id=p_gemini["proposal_id"],
            evaluator_agent="claude",
            verdict="reject",
            findings=["found regression on restart"],
            evidence=[{"kind": "repro_test", "ref": "pytest:fail:1", "summary": "reproducible failure", "verified": True}],
            timestamp="2026-12-25T15:08:00Z",
        )
        rejected_score = self.store.score_proposal(p_gemini["proposal_id"])
        self.assertEqual(rejected_score["decision"], "rejected")

    def test_task_ownership_concurrency_checkpoints_and_handoffs(self):
        claimed = self.store.claim_task(
            task_id="T-SHARED-MEM-01",
            owner_agent="gemini",
            acceptance_criteria=["SQLite store passes unittest", "Hygiene check green"],
            timestamp="2026-12-25T15:00:00Z",
            lease_seconds=1800,
        )
        self.assertEqual(claimed["owner_agent"], "gemini")

        # Another agent cannot duplicate active ownership while lease is valid
        with self.assertRaises(ConflictError):
            self.store.claim_task(
                task_id="T-SHARED-MEM-01",
                owner_agent="claude",
                acceptance_criteria=["Duplicate attempt"],
                timestamp="2026-12-25T15:10:00Z",
            )

        # Non-owner cannot overwrite or close active task
        with self.assertRaises(ConflictError):
            self.store.release_task(
                task_id="T-SHARED-MEM-01",
                owner_agent="claude",
                status="completed",
                timestamp="2026-12-25T15:12:00Z",
                evidence_ref="fake",
            )

        # Save durable checkpoint and verify recovery across restart
        self.store.save_checkpoint(
            task_id="T-SHARED-MEM-01",
            agent="gemini",
            step="tests_written",
            state={"tests_passed": 20, "next_step": "publish_handoff"},
            commit_sha="0" * 40,
            timestamp="2026-12-25T15:15:00Z",
        )
        self.store.close()
        self.store = KnowledgeStore(self.db_path)

        chk = self.store.latest_checkpoint("T-SHARED-MEM-01")
        self.assertIsNotNone(chk)
        self.assertEqual(chk["step"], "tests_written")
        self.assertEqual(chk["state"]["tests_passed"], 20)

        # Completed requires evidence_ref
        with self.assertRaises(ValueError):
            self.store.release_task(
                task_id="T-SHARED-MEM-01",
                owner_agent="gemini",
                status="completed",
                timestamp="2026-12-25T15:20:00Z",
                evidence_ref="",
            )

        done = self.store.release_task(
            task_id="T-SHARED-MEM-01",
            owner_agent="gemini",
            status="completed",
            timestamp="2026-12-25T15:20:00Z",
            evidence_ref="evidence/2026-12-25-shared-knowledge-verification.json",
        )
        self.assertEqual(done["status"], "completed")

        # Expired lease can be reclaimed cleanly
        self.store.claim_task(
            task_id="T-STALLED-01",
            owner_agent="claude",
            acceptance_criteria=["Criterion A"],
            timestamp="2026-12-25T15:00:00Z",
            lease_seconds=60,
        )
        reclaimed = self.store.claim_task(
            task_id="T-STALLED-01",
            owner_agent="chatgpt",
            acceptance_criteria=["Criterion A"],
            timestamp="2026-12-25T15:02:00Z",
            lease_seconds=300,
        )
        self.assertEqual(reclaimed["owner_agent"], "chatgpt")

        # Structured handoff
        ho = self.store.publish_handoff(
            from_agent="gemini",
            to_agent="claude",
            task_id="T-SHARED-MEM-01",
            summary="Implemented SQLite knowledge store and MCP server on PR #3.",
            next_action="Perform independent adversarial review of assurance/knowledge_store.py.",
            blockers=["Independent review pending"],
            evidence_refs=["evidence/2026-12-25-shared-knowledge-verification.json"],
            timestamp="2026-12-25T15:25:00Z",
        )
        self.assertEqual(ho["to_agent"], "claude")
        self.assertEqual(len(self.store.list_handoffs(to_agent="claude")), 1)

    def test_continuous_reevaluation_and_state_snapshot(self):
        self.store.add_record(
            **self._base_record(
                record_id="K-OLD-01",
                topic_key="voice.mlx_whisper",
                claim="mlx-whisper is benchmarked on Mac Studio.",
                verification_status="unverified",
                reevaluate_after="2026-12-25T12:00:00Z",
            )
        )
        due = self.store.due_for_reevaluation(now="2026-12-25T15:00:00Z")
        self.assertEqual(len(due), 1)
        self.assertIn("reevaluation_window_elapsed", due[0]["reasons"])
        self.assertIn("status_unverified", due[0]["reasons"])

        snapshot = self.store.export_state_snapshot(now="2026-12-25T15:00:00Z")
        self.assertEqual(snapshot["record_counts_by_status"]["unverified"], 1)
        self.assertEqual(snapshot["open_contradictions_count"], 0)
        self.assertEqual(len(snapshot["due_for_reevaluation"]), 1)

    def test_validation_rejects_invalid_inputs(self):
        bad_cases = [
            {"kind": "unknown_kind"},
            {"verification_status": "magic"},
            {"confidence": 1.5},
            {"confidence": True},
            {"timestamp": "2026-12-25"},
            {"topic_key": "bad\x00key"},
            {"evidence": [{"kind": "test", "ref": "r1", "summary": "ok", "verified": "yes"}]},
        ]
        for overrides in bad_cases:
            with self.subTest(overrides=overrides), self.assertRaises(ValueError):
                self.store.add_record(**self._base_record(**overrides))


if __name__ == "__main__":
    unittest.main()
