"""Rules for the shared project memory (scripts/knowledge.py)."""

import importlib.util
import json
import subprocess
import tempfile
import unittest
from pathlib import Path

SPEC = importlib.util.spec_from_file_location("knowledge", Path(__file__).parents[1] / "scripts" / "knowledge.py")
knowledge = importlib.util.module_from_spec(SPEC)
SPEC.loader.exec_module(knowledge)

PROOF = [{"check": "python3 -m pytest", "result": "59 passed", "ref": "6495dd9"}]


def rec(**over):
    base = {"topic": "run-ledger", "kind": "decision", "value": "run_ledger.py", "claim": "There is one run ledger.",
            "agent": "claude", "source": "https://github.com/jacattac314/Agent-PMO/pull/6",
            "recorded_at": "2026-12-25T21:00:00Z", "confidence": "high", "evidence": [], "depends_on": [], "supersedes": []}
    return {**base, **over}


class KnowledgeTest(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.root = Path(tmp.name)
        self.store = knowledge.Store(self.root)

    def add(self, *records):
        return self.store.add(list(records))

    def topic(self, name="run-ledger"):
        return json.loads((self.root / "STATE.json").read_text())["topics"][name]

    def refused(self, message, *records):
        before = sorted(p.name for p in self.root.rglob("*.json"))
        with self.assertRaisesRegex(knowledge.Refused, message):
            self.add(*records)
        self.assertEqual(before, sorted(p.name for p in self.root.rglob("*.json")), "a refused batch must write nothing")

    def test_status_comes_from_evidence_not_from_confidence(self):
        self.add(rec(confidence="high"))
        self.assertEqual(self.topic()["status"], "reported")
        self.add(rec(topic="exec", evidence=PROOF, claim="Exact commands run after approval."))
        self.assertEqual(self.topic("exec")["status"], "tested")
        self.assertEqual(self.topic("exec")["evidence"], [{"agent": "claude", **PROOF[0]}])

    def test_verified_needs_evidence_from_two_different_agents(self):
        self.add(rec(evidence=PROOF))
        self.add(rec(agent="gemini"))
        self.assertEqual(self.topic()["status"], "tested", "agreeing without evidence is not verification")
        self.add(rec(agent="chatgpt", evidence=PROOF))
        self.assertEqual(self.topic()["status"], "verified")

    def test_an_agent_cannot_claim_a_status(self):
        self.refused("unknown field: status", rec(status="verified"))

    def test_contradictions_are_kept_and_shown(self):
        self.add(rec(evidence=PROOF))
        self.add(rec(agent="gemini", value="run_history.py", claim="The history file is the ledger."))
        topic = self.topic()
        self.assertEqual(topic["status"], "disputed")
        self.assertEqual({p["value"] for p in topic["positions"]}, {"run_ledger.py", "run_history.py"})
        self.assertIn("Disputed", (self.root / "MEMORY.md").read_text())
        self.assertEqual(self.store.check(), [], "a dispute is information, not a failure")

    def test_settling_a_dispute_keeps_history_and_needs_evidence(self):
        [old] = self.add(rec(agent="gemini", value="run_history.py", claim="The history file is the ledger."))
        self.refused("needs evidence", rec(supersedes=[old]))
        self.add(rec(supersedes=[old], evidence=PROOF))
        self.assertEqual(self.topic()["value"], "run_ledger.py")
        self.assertTrue((self.root / "knowledge" / "records" / f"{old}.json").exists())
        self.assertIn(old, (self.root / "MEMORY.md").read_text())

    def test_the_same_finding_is_not_stored_twice(self):
        self.add(rec())
        self.refused("already recorded", rec(claim="Worded differently.", recorded_at="2026-12-26T01:00:00Z"))
        self.refused("looks like run-ledger", rec(topic="ledger-choice", claim="There is one run ledger"))

    def test_two_agents_cannot_hold_the_same_task(self):
        task = dict(topic="task.unify", kind="task", value="active", claim="Merge the copies into one package.")
        self.add(rec(**task))
        self.refused("already claimed by claude", rec(**task, agent="gemini"))

    def test_a_duplicate_claim_that_arrives_by_merge_fails_the_check(self):
        task = dict(topic="task.unify", kind="task", value="active", claim="Merge the copies into one package.")
        self.add(rec(**task))
        other = rec(**task, agent="gemini")
        (self.root / "knowledge" / "records" / f"{knowledge.record_id(other)}.json").write_text(json.dumps(other))
        self.assertTrue(any("claimed by claude and gemini" in e for e in self.store.check()))

    def test_finishing_a_task_releases_it(self):
        task = dict(topic="task.unify", kind="task", claim="Merge the copies into one package.")
        [mine] = self.add(rec(**task, value="active"))
        self.add(rec(**task, value="done", supersedes=[mine], evidence=PROOF))
        self.assertEqual(self.topic("task.unify")["value"], "done")
        self.refused("needs evidence", rec(topic="task.other", kind="task", value="done", claim="Something else entirely."))

    def test_edited_records_and_stale_summaries_fail_the_check(self):
        [rid] = self.add(rec())
        self.assertEqual(self.store.check(), [])
        (self.root / "MEMORY.md").write_text("# edited by hand\n")
        self.assertTrue(any("MEMORY.md" in e for e in self.store.check()))
        self.store.build()
        path = self.root / "knowledge" / "records" / f"{rid}.json"
        path.write_text(path.read_text().replace("one run ledger", "no run ledger"))
        self.store.build()
        self.assertTrue(any("was edited" in e for e in self.store.check()))

    def test_deleting_or_editing_history_is_caught_against_the_base_branch(self):
        git = lambda *a: subprocess.run(["git", "-c", "user.name=t", "-c", "user.email=t@t", *a], cwd=self.root, check=True, capture_output=True)
        [rid] = self.add(rec())
        git("init", "-q"); git("add", "."); git("commit", "-qm", "base"); git("branch", "base")
        (self.root / "knowledge" / "records" / f"{rid}.json").unlink()
        self.store.build()
        git("add", "."); git("commit", "-qm", "drop")
        self.assertTrue(any("removed or changed" in e for e in self.store.check(base="base")))

    def test_a_task_held_on_another_branch_cannot_be_claimed(self):
        git = lambda *a, cwd=self.root: subprocess.run(["git", "-c", "user.name=t", "-c", "user.email=t@t", *a], cwd=cwd, check=True, capture_output=True)
        with tempfile.TemporaryDirectory() as hub:
            git("init", "-q", "--bare", ".", cwd=hub)
            git("init", "-q", "-b", "gemini-work"); git("remote", "add", "origin", hub)
            [held] = self.store.claim("task.unify", "gemini", "Merge the copies into one package.")
            git("add", "."); git("commit", "-qm", "claim"); git("push", "-q", "origin", "gemini-work")
            git("checkout", "-q", "--orphan", "claude-work"); git("rm", "-rqf", ".")
            with self.assertRaisesRegex(knowledge.Refused, "already claimed by gemini on gemini-work"):
                self.store.claim("task.unify", "claude", "Merge the copies into one package.")
            self.assertEqual(self.store.load(), {})
            self.store.claim("task.other", "claude", "Port the screens to the hub.")

    def test_evidence_must_name_a_commit_that_exists(self):
        git = lambda *a: subprocess.run(["git", "-c", "user.name=t", "-c", "user.email=t@t", *a], cwd=self.root, check=True, capture_output=True, text=True).stdout.strip()
        git("init", "-q"); git("commit", "-qm", "base", "--allow-empty"); git("branch", "base")
        real = git("rev-parse", "HEAD")
        self.add(rec(evidence=[{**PROOF[0], "ref": real}]))
        git("add", "."); git("commit", "-qm", "real")
        self.assertEqual(self.store.check(base="base"), [])
        self.add(rec(topic="exec", claim="Exact commands run after approval.", evidence=[{**PROOF[0], "ref": "deadbeef"}]))
        git("add", "."); git("commit", "-qm", "made up")
        self.assertTrue(any("deadbeef does not exist" in e for e in self.store.check(base="base")))

    def test_a_record_cannot_be_dated_in_the_future(self):
        with self.assertRaisesRegex(knowledge.Refused, "in the future"):
            self.add(rec(recorded_at="2999-01-01T00:00:00Z"))

    def test_private_information_is_refused(self):
        for text in ("mail someone@example.com", "see mac.tail1234.ts.net", "node 100.101.2.3",
                     "in /Users/sam/code", "token ghp_" + "a" * 36, "key sk-" + "b" * 32):
            with self.subTest(text=text):
                self.refused("private", rec(claim=text))

    def test_bad_records_are_refused(self):
        for message, over in (("missing", {"source": ""}), ("agent", {"agent": "grok"}), ("time zone", {"recorded_at": "2026-12-25T21:00:00"}),
                              ("kind", {"kind": "opinion"}), ("evidence", {"evidence": [{"check": "ran tests", "result": "ok", "ref": "trust me"}]}),
                              ("unknown record", {"supersedes": ["nope"]}), ("unknown topic", {"depends_on": ["nope"]}), ("topic", {"topic": "../x"})):
            with self.subTest(message=message):
                self.refused(message, rec(**over))

    def test_lists_of_the_wrong_thing_are_refused_not_a_crash(self):
        self.refused("must list names", rec(supersedes=[{}]))
        self.refused("must list names", rec(depends_on=[["x"]]))

    def test_every_agent_sees_the_same_state_id_whatever_the_order(self):
        a, b = rec(), rec(topic="exec", agent="gemini", claim="Exact commands run after approval.")
        self.add(a, b)
        with tempfile.TemporaryDirectory() as other:
            knowledge.Store(Path(other)).add([b])
            knowledge.Store(Path(other)).add([a])
            for name in ("STATE.json", "MEMORY.md"):
                self.assertEqual((self.root / name).read_bytes(), (Path(other) / name).read_bytes())

    def test_search_finds_by_word_and_ranks_topic_matches(self):
        self.add(rec(), rec(topic="exec", claim="Commands run after Face ID approval."))
        self.assertEqual([r["topic"] for r in self.store.search("approval commands")], ["exec"])

    def test_pr_mode_allows_record_only_commits_and_rejects_summary_edits(self):
        git = lambda *a: subprocess.run(
            ["git", "-c", "user.name=t", "-c", "user.email=t@t", *a],
            cwd=self.root,
            check=True,
            capture_output=True,
            text=True,
        )
        self.add(rec())
        git("init", "-q", "-b", "main")
        git("add", ".")
        git("commit", "-qm", "base")
        git("checkout", "-qb", "feat/agent-a")
        before_mem = (self.root / "MEMORY.md").read_text()
        self.store.add([rec(topic="exec", claim="Exact commands run after approval.")], rebuild=False)
        self.assertEqual((self.root / "MEMORY.md").read_text(), before_mem)
        git("add", ".")
        git("commit", "-qm", "add record only")
        self.assertEqual(self.store.check(base="main", mode="pr"), [])
        # Editing MEMORY.md directly on a feature PR must fail PR-mode check.
        self.store.build()
        git("add", "MEMORY.md", "STATE.json")
        git("commit", "-qm", "touch generated summaries")
        errors = self.store.check(base="main", mode="pr")
        self.assertTrue(any("MEMORY.md" in e and "main" in e for e in errors), errors)
        self.assertTrue(any("STATE.json" in e and "main" in e for e in errors), errors)

    def test_two_parallel_agent_branches_merge_with_zero_conflicts(self):
        git = lambda *a: subprocess.run(
            ["git", "-c", "user.name=t", "-c", "user.email=t@t", *a],
            cwd=self.root,
            check=True,
            capture_output=True,
            text=True,
        )
        self.add(rec())
        git("init", "-q", "-b", "main")
        git("add", ".")
        git("commit", "-qm", "base")

        git("checkout", "-qb", "agent-claude", "main")
        self.store.add([rec(topic="exec", agent="claude", claim="Exact commands run after approval.")], rebuild=False)
        git("add", ".")
        git("commit", "-qm", "claude record")
        self.assertEqual(self.store.check(base="main", mode="pr"), [])

        git("checkout", "-qb", "agent-gemini", "main")
        self.store.add([rec(topic="sandbox", agent="gemini", claim="Sandbox blocks network egress.")], rebuild=False)
        git("add", ".")
        git("commit", "-qm", "gemini record")
        self.assertEqual(self.store.check(base="main", mode="pr"), [])

        git("checkout", "-q", "main")
        git("merge", "--no-edit", "agent-claude")
        git("merge", "--no-edit", "agent-gemini")
        self.store.build()
        self.assertEqual(self.store.check(mode="main"), [])
        state = json.loads((self.root / "STATE.json").read_text())
        self.assertIn("exec", state["topics"])
        self.assertIn("sandbox", state["topics"])


if __name__ == "__main__":
    unittest.main()
