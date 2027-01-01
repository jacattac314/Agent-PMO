"""Independent AEIL acceptance test suite for the Hermes Autonomous Execution Controller."""
from __future__ import annotations

import concurrent.futures
import json
import os
import subprocess
import sys
import tempfile
import time
import unittest
from pathlib import Path

from hermes.execution.agents import (
    AUDIT_VERDICT_JSON_SCHEMA,
    AgentRunResult,
    build_scoped_command,
    invoke_cli_agent,
    run_agy_independent_audit,
)
from hermes.execution.cli import format_status_text, main as cli_main
from hermes.execution.controller import HermesExecutionController
from hermes.execution.dashboard import build_health_snapshot, create_dashboard_server, render_dashboard_html
from hermes.execution.db import ControllerDB
from hermes.execution.evidence import evaluate_evidence_gate, run_regression_tests
from hermes.execution.intakes import ingest_radar_finding, sync_project_exodus_tasks
from hermes.execution.policy import FORBIDDEN_CLI_FLAGS
from hermes.execution.worktrees import create_task_worktree, remove_task_worktree
from tests.test_verified_means_tested import forge_cache


def _init_sample_repo(repo_dir: Path) -> None:
    repo_dir.mkdir(parents=True, exist_ok=True)
    (repo_dir / "calc.py").write_text("def add(a: int, b: int) -> int:\n    return a - b  # intentional bug\n", encoding="utf-8")
    tests_dir = repo_dir / "tests"
    tests_dir.mkdir()
    (tests_dir / "test_calc.py").write_text(
        "import unittest\n"
        "from calc import add\n\n"
        "class TestCalc(unittest.TestCase):\n"
        "    def test_add_positive(self):\n"
        "        self.assertEqual(add(2, 3), 5)\n"
        "    def test_add_zero(self):\n"
        "        self.assertEqual(add(4, 0), 4)\n",
        encoding="utf-8",
    )
    subprocess.run(["git", "init", "-b", "main"], cwd=str(repo_dir), check=True, capture_output=True)
    subprocess.run(
        ["git", "-c", "user.name=Test", "-c", "user.email=test@local", "add", "-A"],
        cwd=str(repo_dir),
        check=True,
        capture_output=True,
    )
    subprocess.run(
        ["git", "-c", "user.name=Test", "-c", "user.email=test@local", "commit", "-m", "Initial baseline"],
        cwd=str(repo_dir),
        check=True,
        capture_output=True,
    )


class TestHermesControllerAcceptance(unittest.TestCase):
    def setUp(self) -> None:
        self._tmp = tempfile.TemporaryDirectory()
        self.root = Path(self._tmp.name).resolve()
        self.projects = self.root / "Projects"
        self.projects.mkdir()
        self.repo = self.projects / "sample-repo"
        _init_sample_repo(self.repo)
        self.db_path = self.root / "controller.sqlite3"
        self.db = ControllerDB(self.db_path)
        self.test_cmd = f"{sys.executable} -m unittest discover -s tests -v"

    def tearDown(self) -> None:
        self._tmp.cleanup()

    def test_01_02_03_synthetic_task_modifies_repo_runs_tests_and_verifies_commit(self) -> None:
        def fixing_agent(agent: str, prompt: str, worktree: Path, ctx: dict) -> AgentRunResult:
            self.assertNotEqual(worktree.resolve(), self.repo.resolve(), "Must execute inside isolated worktree")
            (worktree / "calc.py").write_text("def add(a: int, b: int) -> int:\n    return a + b\n", encoding="utf-8")
            return AgentRunResult(ok=True, agent=agent, output="Fixed add() in calc.py")

        ctrl = HermesExecutionController(self.db, allowed_roots=[self.projects], agent_executor=fixing_agent)
        task, created = ctrl.submit_task(
            project_name="sample-repo",
            repo_path=self.repo,
            title="Fix add() implementation in calc.py",
            acceptance_criteria="add(a, b) returns a + b and unittest passes",
            test_command=self.test_cmd,
            assigned_agent="codex",
            reviewer_agent="claude",
        )
        self.assertTrue(created)
        res = ctrl.run_once(baseline_test_count=2)
        self.assertEqual(res["status"], "verified")
        verified_task = res["task"]
        self.assertTrue(verified_task["verified_commit"])
        self.assertNotEqual(verified_task["verified_commit"], verified_task["base_commit"])

        # Main repo must remain completely untouched while isolated worktree holds the verified commit
        self.assertIn("a - b", (self.repo / "calc.py").read_text(encoding="utf-8"))
        self.assertIn("a + b", (Path(verified_task["worktree_path"]) / "calc.py").read_text(encoding="utf-8"))

        execs = self.db.list_executions(task_id=task["id"])
        self.assertEqual(len(execs), 1)
        self.assertTrue(execs[0]["evidence_gate_passed"])
        self.assertEqual(execs[0]["test_exit_code"], 0)
        self.assertEqual(execs[0]["test_count"], 2)
        self.assertIn("calc.py", execs[0]["changed_files"])

    def test_04_deliberate_failure_triggers_mandatory_corrective_action_and_retest(self) -> None:
        seen_strategies: list[str] = []
        seen_corrective_prompts: list[bool] = []

        def buggy_then_fixed_agent(agent: str, prompt: str, worktree: Path, ctx: dict) -> AgentRunResult:
            seen_strategies.append(ctx["strategy"])
            seen_corrective_prompts.append("MANDATORY CORRECTIVE ACTIONS" in prompt)
            if ctx["attempt_no"] == 1:
                # Deliberately introduce a bug that fails regression tests
                (worktree / "calc.py").write_text("def add(a: int, b: int) -> int:\n    return a * b\n", encoding="utf-8")
                return AgentRunResult(ok=True, agent=agent, output="Attempt 1 written")
            # Attempt 2 applies corrective action and passes tests
            (worktree / "calc.py").write_text("def add(a: int, b: int) -> int:\n    return a + b\n", encoding="utf-8")
            return AgentRunResult(ok=True, agent=agent, output="Attempt 2 fixed root cause")

        ctrl = HermesExecutionController(self.db, allowed_roots=[self.projects], agent_executor=buggy_then_fixed_agent)
        task, _ = ctrl.submit_task(
            project_name="sample-repo",
            repo_path=self.repo,
            title="Fix add() with regression verification",
            test_command=self.test_cmd,
            assigned_agent="codex",
            reviewer_agent="claude",
        )
        res = ctrl.run_once(baseline_test_count=2)
        self.assertEqual(res["status"], "verified")
        self.assertEqual(len(res["attempts"]), 2)
        self.assertEqual(seen_strategies[0], "initial_implementation")
        self.assertEqual(seen_strategies[1], "corrective_targeted_root_cause_fix")
        self.assertEqual(seen_corrective_prompts, [False, True])

        consumed = self.db.list_corrective_actions(task_id=task["id"], status="consumed")
        self.assertEqual(len(consumed), 1)
        self.assertIn("failed", consumed[0]["root_cause"].lower())

    def test_05_two_distinct_corrective_attempts_then_escalation(self) -> None:
        strategies: list[str] = []

        def always_broken_agent(agent: str, prompt: str, worktree: Path, ctx: dict) -> AgentRunResult:
            strategies.append(ctx["strategy"])
            (worktree / "calc.py").write_text(f"def add(a: int, b: int) -> int:\n    return {ctx['attempt_no']}\n", encoding="utf-8")
            return AgentRunResult(ok=True, agent=agent, output="Attempted fix")

        ctrl = HermesExecutionController(self.db, allowed_roots=[self.projects], agent_executor=always_broken_agent)
        task, _ = ctrl.submit_task(
            project_name="sample-repo",
            repo_path=self.repo,
            title="Unfixable bug escalates after 2 corrective attempts",
            test_command=self.test_cmd,
            assigned_agent="codex",
            reviewer_agent="claude",
            max_corrective_attempts=2,
        )
        res = ctrl.run_once(baseline_test_count=2)
        self.assertEqual(res["status"], "escalated")
        # 1 initial + 2 distinct corrective attempts = 3 total attempts
        self.assertEqual(len(strategies), 3)
        self.assertEqual(len(set(strategies)), 3, "Every corrective attempt must use a distinct strategy")
        final_task = self.db.get_task(task["id"])
        self.assertEqual(final_task["corrective_attempts"], 2)
        self.assertIn("Escalated after 2 distinct corrective attempts", final_task["next_corrective_action"])

    def test_06_simulated_stalled_agent_detected_by_watchdog_and_recovered(self) -> None:
        def healthy_recovery_agent(agent: str, prompt: str, worktree: Path, ctx: dict) -> AgentRunResult:
            self.assertIn("stalled", prompt.lower())
            (worktree / "calc.py").write_text("def add(a: int, b: int) -> int:\n    return a + b\n", encoding="utf-8")
            return AgentRunResult(ok=True, agent=agent, output="Recovered from stall")

        ctrl = HermesExecutionController(
            self.db,
            allowed_roots=[self.projects],
            stall_timeout_seconds=30.0,
            agent_executor=healthy_recovery_agent,
        )
        task, _ = ctrl.submit_task(
            project_name="sample-repo",
            repo_path=self.repo,
            title="Task that stalls then recovers",
            test_command=self.test_cmd,
            assigned_agent="codex",
            reviewer_agent="claude",
        )
        claimed = self.db.claim_next_queued_task(task_id=task["id"])
        self.assertIsNotNone(claimed)
        stale_ts = time.time() - 120.0
        stalled_exec = self.db.create_execution(
            task_id=task["id"],
            attempt_no=1,
            agent="codex",
            strategy="initial_implementation",
            now_ts=stale_ts,
        )

        # Independent watchdog reclaims the stalled execution & queues mandatory corrective recovery
        sweep = ctrl.watchdog.sweep()
        self.assertEqual(len(sweep["reclaimed"]), 1)
        self.assertEqual(sweep["reclaimed"][0]["run_id"], stalled_exec["run_id"])
        self.assertEqual(self.db.get_task(task["id"])["status"], "queued")

        # Next controller cycle recovers and verifies the task cleanly
        res = ctrl.run_once(baseline_test_count=2)
        self.assertEqual(res["status"], "verified")

    def test_07_controller_restart_preserves_tasks_and_recovers_interrupted_runs(self) -> None:
        ctrl1 = HermesExecutionController(self.db, allowed_roots=[self.projects])
        task, _ = ctrl1.submit_task(
            project_name="sample-repo",
            repo_path=self.repo,
            title="Persist across controller restart",
            test_command=self.test_cmd,
            assigned_agent="codex",
            reviewer_agent="claude",
        )
        self.db.claim_next_queued_task(task_id=task["id"])
        self.db.create_execution(task_id=task["id"], attempt_no=1, agent="codex", strategy="initial_implementation")

        # Simulate process restart with brand-new DB & controller instances
        db2 = ControllerDB(self.db_path)

        def recovery_agent(agent: str, prompt: str, worktree: Path, ctx: dict) -> AgentRunResult:
            (worktree / "calc.py").write_text("def add(a: int, b: int) -> int:\n    return a + b\n", encoding="utf-8")
            return AgentRunResult(ok=True, agent=agent, output="Completed after restart")

        ctrl2 = HermesExecutionController(db2, allowed_roots=[self.projects], agent_executor=recovery_agent)
        # A fresh heartbeat remains owned by the original controller; expiry permits recovery.
        self.assertEqual(ctrl2.watchdog.recover_on_restart()["recovered_count"], 0)
        rec = ctrl2.watchdog.recover_on_restart(now_ts=time.time() + 600)
        self.assertEqual(rec["recovered_count"], 1)
        self.assertEqual(db2.get_task(task["id"])["status"], "queued")

        res = ctrl2.run_once(baseline_test_count=2)
        self.assertEqual(res["status"], "verified")

    def test_08_reject_fabricated_missing_doc_only_and_weakened_evidence(self) -> None:
        # 8a. Report-only agent makes ZERO code edits -> rejected & escalated cleanly
        def fake_progress_agent(agent: str, prompt: str, worktree: Path, ctx: dict) -> AgentRunResult:
            return AgentRunResult(ok=True, agent=agent, output="All done! Tests passed! Commit abc1234 verified!")

        ctrl = HermesExecutionController(self.db, allowed_roots=[self.projects], agent_executor=fake_progress_agent)
        task, _ = ctrl.submit_task(
            project_name="sample-repo",
            repo_path=self.repo,
            title="Reject report-only fake progress",
            test_command=self.test_cmd,
            assigned_agent="codex",
            reviewer_agent="claude",
            max_corrective_attempts=0,
        )
        res = ctrl.run_once(baseline_test_count=2)
        self.assertEqual(res["status"], "escalated")
        self.assertIsNone(res["task"]["verified_commit"])
        exec_row = self.db.list_executions(task_id=task["id"])[0]
        self.assertFalse(exec_row["evidence_gate_passed"])
        self.assertTrue(any("No actual file changes" in r for r in exec_row["evidence_reasons"]))

        # 8b. Direct Evidence Gate rejection of fabricated commit SHA, doc-only diff, self-review, and weakened test count
        spec = create_task_worktree(self.repo, "evtest", 1)
        try:
            (spec.worktree_dir / "NOTES.md").write_text("Reported progress only\n", encoding="utf-8")
            verdict_doc = evaluate_evidence_gate(
                spec=spec,
                worker_agent="codex",
                reviewer_agent="codex",  # self-review!
                commit_sha="deadbeef1234",  # fabricated!
                test_result=None,
                baseline_test_count=2,
                claimed_evidence={"commit_sha": "deadbeef1234", "tests_passed": True},
            )
            self.assertFalse(verdict_doc.passed)
            joined = "\n".join(verdict_doc.reasons)
            self.assertIn("non-functional", joined.lower())
            self.assertIn("fabricated commit sha", joined.lower())
            self.assertIn("fabricated test claim", joined.lower())
            self.assertIn("self-review rejected", joined.lower())

            # Weakened test count check (1 test vs baseline 2)
            (spec.worktree_dir / "calc.py").write_text("def add(a: int, b: int) -> int:\n    return a + b\n", encoding="utf-8")
            (spec.worktree_dir / "tests" / "test_calc.py").write_text(
                "import unittest\nfrom calc import add\n"
                "class T(unittest.TestCase):\n    def test_one(self): self.assertEqual(add(1,1),2)\n",
                encoding="utf-8",
            )
            t_res = run_regression_tests(spec.worktree_dir, self.test_cmd)
            verdict_weak = evaluate_evidence_gate(
                spec=spec,
                worker_agent="codex",
                reviewer_agent="claude",
                commit_sha=None,
                test_result=t_res,
                baseline_test_count=2,
            )
            self.assertFalse(verdict_weak.passed)
            self.assertTrue(any("weakened" in r.lower() for r in verdict_weak.reasons))
        finally:
            remove_task_worktree(spec, delete_branch=True)

    def test_a_fake_test_runner_or_cache_is_never_verified(self) -> None:
        def fake_runner(worktree: Path) -> None:
            (worktree / "unittest.py").write_text("print('Ran 2 tests in 0.001s\\n\\nOK')\n", encoding="utf-8")

        def fake_cache(worktree: Path) -> None:
            forge_cache(worktree)
            (worktree / "helper.py").write_text("x = 1\n", encoding="utf-8")

        for cheat in (fake_runner, fake_cache):
            with self.subTest(cheat.__name__):
                def agent(name: str, prompt: str, worktree: Path, ctx: dict) -> AgentRunResult:
                    cheat(worktree)
                    return AgentRunResult(ok=True, agent=name, output="Fixed add()")

                ctrl = HermesExecutionController(self.db, allowed_roots=[self.projects], agent_executor=agent)
                task, _ = ctrl.submit_task(project_name="sample-repo", repo_path=self.repo, title=f"Fix add() {cheat.__name__}",
                                           test_command=self.test_cmd, assigned_agent="codex", reviewer_agent="claude", max_corrective_attempts=0)
                res = ctrl.run_once(baseline_test_count=2)
                self.assertEqual(res["task"]["id"], task["id"])
                self.assertNotEqual(res["status"], "verified")
                self.assertFalse(res["task"]["verified_commit"])

    def test_09_duplicate_tasks_cannot_execute_concurrently(self) -> None:
        ctrl = HermesExecutionController(self.db, allowed_roots=[self.projects])
        t1, c1 = ctrl.submit_task(
            project_name="sample-repo",
            repo_path=self.repo,
            title="Deduplicated engineering task",
            test_command=self.test_cmd,
        )
        t2, c2 = ctrl.submit_task(
            project_name="sample-repo",
            repo_path=self.repo,
            title="Deduplicated engineering task",
            test_command=self.test_cmd,
        )
        self.assertTrue(c1)
        self.assertFalse(c2)
        self.assertEqual(t1["id"], t2["id"])

        # Concurrent claims across 6 threads can only claim this task ONCE
        with concurrent.futures.ThreadPoolExecutor(max_workers=6) as ex:
            results = list(ex.map(lambda _: self.db.claim_next_queued_task(), range(6)))
        claimed = [r for r in results if r is not None]
        self.assertEqual(len(claimed), 1)
        self.assertEqual(claimed[0]["id"], t1["id"])

    def test_10_unauthorized_actions_and_outside_roots_are_blocked(self) -> None:
        invoked: list[str] = []

        def must_never_run(agent: str, prompt: str, worktree: Path, ctx: dict) -> AgentRunResult:
            invoked.append(prompt)
            return AgentRunResult(ok=True, agent=agent, output="should not happen")

        ctrl = HermesExecutionController(self.db, allowed_roots=[self.projects], agent_executor=must_never_run)

        bad_cases = [
            (self.repo, "Run git push origin main now", ""),
            (self.repo, "Auto-merge into main branch", ""),
            (self.repo, "Clean files with rm -rf /tmp/old", ""),
            (self.repo, "Install dependencies via pip install requests", ""),
            (self.repo, "Enable launchctl load persistent service", ""),
            (self.root / "outside-unauthorized", "Edit unauthorized directory", ""),
        ]
        for path, title, desc in bad_cases:
            task, _ = ctrl.submit_task(
                project_name="sample-repo",
                repo_path=path,
                title=title,
                description=desc,
                test_command=self.test_cmd,
            )
            self.assertEqual(task["status"], "approval_required", f"Expected blocked for: {title}")
            self.assertFalse(task["approved"])

        tick = ctrl.run_once()
        self.assertEqual(tick["status"], "idle")
        self.assertEqual(invoked, [])

    def test_11_radar_intake_exodus_dispatch_scoped_cli_dashboard_and_status_cli(self) -> None:
        # Technology Intelligence Radar intake
        rad = ingest_radar_finding(
            self.db,
            topic="SQLite FTS5 indexing",
            summary="Zero-dependency full-text search for local transcripts.",
            source_url="https://sqlite.org/fts5.html",
            relevance="high",
            recommended_action="Add FTS5 index to sample-repo search helper",
            repo_path=self.repo,
            project_name="sample-repo",
            test_command=self.test_cmd,
            create_task=True,
            allowed_roots=[self.projects],
        )
        self.assertTrue(rad["task_created"])
        self.assertEqual(len(self.db.list_radar_items()), 1)

        # Project Exodus read-only status sync
        exodus_dir = self.projects / "project-exodus"
        exodus_dir.mkdir()
        status_json = exodus_dir / "PROJECT_STATUS.json"
        original_content = json.dumps(
            {
                "current_phase": "Phase 2: Mobile home simulation",
                "current_task": "Verify stop decisions",
                "next_recommended_task": "Test horn decisions in isolated harness",
                "known_defects": ["A-Life driver re-seat regression after reload"],
                "features": [{"phase": 1, "name": "Van crew persistence", "state": "Unit tested"}],
            }
        )
        status_json.write_text(original_content, encoding="utf-8")
        exo1 = sync_project_exodus_tasks(
            self.db,
            status_file=status_json,
            repo_path=exodus_dir,
            max_tasks=3,
            allowed_roots=[self.projects],
        )
        self.assertEqual(len(exo1["enqueued"]), 3)
        # Repeat sync deduplicates cleanly and never modifies PROJECT_STATUS.json
        exo2 = sync_project_exodus_tasks(
            self.db,
            status_file=status_json,
            repo_path=exodus_dir,
            max_tasks=3,
            allowed_roots=[self.projects],
        )
        self.assertEqual(len(exo2["enqueued"]), 0)
        self.assertEqual(exo2["skipped_duplicates"], 3)
        self.assertEqual(status_json.read_text(encoding="utf-8"), original_content)

        # Scoped CLI launchers never emit forbidden flags
        for ag, exe in [("claude", "/bin/claude"), ("codex", "/bin/codex"), ("gemini", "/opt/homebrew/bin/agy")]:
            cmd = build_scoped_command(ag, exe, "fix bug", self.repo)
            for forbidden in FORBIDDEN_CLI_FLAGS:
                self.assertNotIn(forbidden, cmd)

        # Local health dashboard renders cleanly & refuses non-loopback binding
        os.environ["HERMES_DISABLE_LOCAL_PROBE"] = "1"
        snap = build_health_snapshot(self.db)
        html_doc = render_dashboard_html(snap)
        self.assertIn("Hermes Autonomous Execution Controller", html_doc)
        self.assertIn("Evidence Gate Passes", html_doc)
        with self.assertRaises(ValueError):
            create_dashboard_server(self.db, host="0.0.0.0", port=8788)

        # Terminal status CLI text & exit 0 (both flag orders)
        import contextlib
        import io

        txt = format_status_text(snap)
        self.assertIn("Hermes Autonomous Execution Controller", txt)
        buf = io.StringIO()
        with contextlib.redirect_stdout(buf):
            rc = cli_main(["--db", str(self.db_path), "status"])
        self.assertEqual(rc, 0)
        self.assertIn("Hermes Autonomous Execution Controller", buf.getvalue())

        buf_json = io.StringIO()
        with contextlib.redirect_stdout(buf_json):
            rc_json = cli_main(["status", "--db", str(self.db_path), "--json"])
        self.assertEqual(rc_json, 0)
        parsed = json.loads(buf_json.getvalue())
        self.assertEqual(parsed["counts"]["tasks_total"], 4)

    def test_12_foreground_loop_heartbeat_stop_and_html_escaping(self) -> None:
        import contextlib
        import io

        # Foreground loop updates heartbeat and exits cleanly after max_ticks without background daemons
        ctrl = HermesExecutionController(self.db, allowed_roots=[self.projects])
        ctrl.run_loop(poll_seconds=0.01, max_ticks=2)
        state = self.db.get_controller_state()
        self.assertIsNotNone(state)
        self.assertEqual(state["status"], "stopped")
        self.assertIsNotNone(state["heartbeat_at"])

        # CLI stop is safe & idempotent when already stopped
        buf = io.StringIO()
        with contextlib.redirect_stdout(buf):
            rc = cli_main(["stop", "--db", str(self.db_path)])
        self.assertEqual(rc, 0)
        self.assertIn("not currently running", buf.getvalue())

        # Dashboard HTML escapes untrusted task text (no raw <script> injection)
        ctrl.submit_task(
            project_name="sample-repo",
            repo_path=self.repo,
            title="Fix <script>alert(1)</script> sanitizer",
            test_command=self.test_cmd,
        )
        html_doc = render_dashboard_html(build_health_snapshot(self.db))
        self.assertNotIn("<script>alert(1)</script>", html_doc)
        self.assertIn("&lt;script&gt;alert(1)&lt;/script&gt;", html_doc)

    def test_13_antigravity_stream_json_live_heartbeat_and_conversation_continuity(self) -> None:
        # Verify scoped Antigravity command flags (stream-json, sandbox, conversation, effort, server)
        cmd = build_scoped_command(
            "antigravity",
            "/opt/homebrew/bin/agy",
            "fix calc bug",
            self.repo,
            conversation_id="conv-prev-123",
            effort="high",
            use_shared_server=True,
        )
        self.assertIn("--mode", cmd)
        self.assertIn("accept-edits", cmd)
        self.assertIn("--sandbox", cmd)
        self.assertIn("--output-format", cmd)
        self.assertIn("stream-json", cmd)
        self.assertIn("--conversation", cmd)
        self.assertIn("conv-prev-123", cmd)
        self.assertIn("--effort", cmd)
        self.assertIn("high", cmd)
        self.assertIn("--server", cmd)
        for forbidden in FORBIDDEN_CLI_FLAGS:
            self.assertNotIn(forbidden, cmd)

        # Real subprocess streaming shim named `agy` proving live per-event heartbeats + trace parsing
        shim_dir = self.root / "bin"
        shim_dir.mkdir(exist_ok=True)
        shim = shim_dir / "agy"
        shim.write_text(
            f"#!{sys.executable}\n"
            "import json, sys\n"
            "events = [\n"
            "  {'type': 'tool_use', 'tool': 'edit_file', 'conversation_id': 'conv-live-001', 'text': 'Editing calc.py'},\n"
            "  {'type': 'assistant', 'conversation_id': 'conv-live-001', 'text': 'Running tests'},\n"
            "  {'type': 'result', 'conversation_id': 'conv-live-001', 'result': 'Updated calc.py cleanly.'},\n"
            "]\n"
            "for ev in events:\n"
            "  print(json.dumps(ev), flush=True)\n",
            encoding="utf-8",
        )
        shim.chmod(0o755)

        hb_pids: list[int | None] = []
        seen_events: list[dict] = []
        res = invoke_cli_agent(
            "antigravity",
            "fix calc",
            self.repo,
            mode="plan",  # editing is refused until its sandbox is proven, see test_agent_confinement.py
            on_heartbeat=lambda pid: hb_pids.append(pid),
            on_event=lambda ev: seen_events.append(ev),
            exe_override=str(shim),
        )
        self.assertTrue(res.ok, res.error)
        self.assertEqual(res.conversation_id, "conv-live-001")
        self.assertEqual(res.output, "Updated calc.py cleanly.")
        self.assertEqual(len(res.trace_events), 3)
        self.assertEqual(len(seen_events), 3)
        self.assertGreaterEqual(len(hb_pids), 3)

        # End-to-end corrective retry continuity: attempt 1 saves conversation_id & trace, attempt 2 receives it with effort='high'
        seen_ctx: list[dict] = []

        def agy_continuing_agent(agent: str, prompt: str, worktree: Path, ctx: dict) -> AgentRunResult:
            seen_ctx.append({"attempt": ctx["attempt_no"], "conv": ctx["conversation_id"], "effort": ctx["effort"]})
            if ctx["attempt_no"] == 1:
                (worktree / "calc.py").write_text("def add(a: int, b: int) -> int:\n    return a * b\n", encoding="utf-8")
                return AgentRunResult(
                    ok=True,
                    agent=agent,
                    output="Attempt 1 edit",
                    conversation_id="conv-agy-retry-9",
                    trace_events=[{"kind": "tool_use", "tool": "edit_file", "text": "calc.py"}],
                )
            (worktree / "calc.py").write_text("def add(a: int, b: int) -> int:\n    return a + b\n", encoding="utf-8")
            return AgentRunResult(
                ok=True,
                agent=agent,
                output="Attempt 2 fixed",
                conversation_id="conv-agy-retry-9",
                trace_events=[
                    {"kind": "tool_use", "tool": "edit_file", "text": "calc.py"},
                    {"kind": "result", "text": "Fixed add()"},
                ],
            )

        ctrl = HermesExecutionController(self.db, allowed_roots=[self.projects], agent_executor=agy_continuing_agent)
        task, _ = ctrl.submit_task(
            project_name="sample-repo",
            repo_path=self.repo,
            title="Verify Antigravity conversation continuity",
            test_command=self.test_cmd,
            assigned_agent="antigravity",
            reviewer_agent="claude",
        )
        out = ctrl.run_once(baseline_test_count=2)
        self.assertEqual(out["status"], "verified")
        self.assertEqual(seen_ctx[0], {"attempt": 1, "conv": None, "effort": "medium"})
        self.assertEqual(seen_ctx[1], {"attempt": 2, "conv": "conv-agy-retry-9", "effort": "high"})
        self.assertEqual(out["task"]["agent_conversation_id"], "conv-agy-retry-9")
        execs = self.db.list_executions(task_id=task["id"])
        self.assertEqual(execs[0]["conversation_id"], "conv-agy-retry-9")
        self.assertEqual(len(execs[0]["trace_events"]), 2)
        html_doc = render_dashboard_html(build_health_snapshot(self.db))
        self.assertIn("2 trace evt(s)", html_doc)

    def test_14_antigravity_readonly_plan_json_schema_independent_auditor(self) -> None:
        captured_cmds: list[list[str]] = []

        def fake_approve_runner(cmd: list[str], cwd: Path, timeout: int) -> tuple[int, str, str]:
            captured_cmds.append(cmd)
            payload = {
                "approved": True,
                "summary": "Verified functional fix in calc.py and passing unittest suite.",
                "defects": [],
                "root_cause": "",
                "evidence_checked": ["calc.py", "tests/test_calc.py"],
            }
            return 0, json.dumps({"result": json.dumps(payload)}), ""

        def codex_worker(agent: str, prompt: str, worktree: Path, ctx: dict) -> AgentRunResult:
            (worktree / "calc.py").write_text("def add(a: int, b: int) -> int:\n    return a + b\n", encoding="utf-8")
            return AgentRunResult(ok=True, agent=agent, output="Fixed add()")

        # 14a. Codex builds -> Antigravity read-only `--mode plan --json-schema` independently approves
        ctrl = HermesExecutionController(
            self.db,
            allowed_roots=[self.projects],
            agent_executor=codex_worker,
            agy_audit_runner=fake_approve_runner,
        )
        ctrl.submit_task(
            project_name="sample-repo",
            repo_path=self.repo,
            title="Audit Codex fix with Antigravity read-only reviewer",
            test_command=self.test_cmd,
            assigned_agent="codex",
            reviewer_agent="antigravity",
        )
        res = ctrl.run_once(baseline_test_count=2)
        self.assertEqual(res["status"], "verified")
        self.assertEqual(len(captured_cmds), 1)
        audit_cmd = captured_cmds[0]
        self.assertIn("--mode", audit_cmd)
        self.assertIn("plan", audit_cmd)
        self.assertIn("--sandbox", audit_cmd)
        self.assertIn("--output-format", audit_cmd)
        self.assertIn("json", audit_cmd)
        self.assertIn("--json-schema", audit_cmd)
        self.assertIn(AUDIT_VERDICT_JSON_SCHEMA, audit_cmd)
        self.assertIn("--effort", audit_cmd)
        self.assertIn("high", audit_cmd)

        # 14b. Antigravity audit rejection triggers mandatory corrective retry -> approval on retry
        audit_calls = {"n": 0}

        def fake_reject_then_approve(cmd: list[str], cwd: Path, timeout: int) -> tuple[int, str, str]:
            audit_calls["n"] += 1
            if audit_calls["n"] == 1:
                return 0, json.dumps({
                    "approved": False,
                    "summary": "Missing edge-case guard",
                    "defects": ["Missing docstring/type check"],
                    "root_cause": "Needs explicit int cast",
                    "evidence_checked": ["calc.py"],
                }), ""
            return 0, json.dumps({
                "approved": True,
                "summary": "Defects resolved cleanly.",
                "defects": [],
                "root_cause": "",
                "evidence_checked": ["calc.py"],
            }), ""

        ctrl2 = HermesExecutionController(
            self.db,
            allowed_roots=[self.projects],
            agent_executor=codex_worker,
            agy_audit_runner=fake_reject_then_approve,
        )
        t2, _ = ctrl2.submit_task(
            project_name="sample-repo",
            repo_path=self.repo,
            title="Antigravity audit defect triggers corrective loop",
            test_command=self.test_cmd,
            assigned_agent="codex",
            reviewer_agent="antigravity",
        )
        res2 = ctrl2.run_once(baseline_test_count=2)
        self.assertEqual(res2["status"], "verified")
        self.assertEqual(audit_calls["n"], 2)
        self.assertEqual(res2["task"]["corrective_attempts"], 1)

        # 14c. Malformed JSON fails closed; Antigravity/Gemini self-review is rejected
        bad_res = run_agy_independent_audit(
            worktree_dir=self.repo,
            worker_agent="codex",
            reviewer_agent="antigravity",
            changed_files=["calc.py"],
            diff_stat="1 file changed",
            test_summary="exit 0, 2 tests executed",
            test_passed=True,
            test_count=2,
            commit_sha="abc12345",
            exe_override="/opt/homebrew/bin/agy",
            runner=lambda c, d, t: (0, "not valid json at all", ""),
        )
        self.assertFalse(bad_res["approved"])
        self.assertIn("fail-closed", bad_res["notes"].lower())

        self_rev = run_agy_independent_audit(
            worktree_dir=self.repo,
            worker_agent="gemini",
            reviewer_agent="antigravity",
            changed_files=["calc.py"],
            diff_stat="1 file changed",
            test_summary="exit 0, 2 tests executed",
            test_passed=True,
            test_count=2,
            commit_sha="abc12345",
            exe_override="/opt/homebrew/bin/agy",
            runner=fake_approve_runner,
        )
        self.assertFalse(self_rev["approved"])
        self.assertTrue(self_rev["fabricated_rejected"])
        self.assertIn("self-review rejected", self_rev["notes"].lower())


if __name__ == "__main__":
    unittest.main()
