"""Regression tests for P0/P1 storage, concurrency, dispatcher, controller, and SSE fixes."""

from __future__ import annotations

import datetime as dt
import json
import re
import sqlite3
import sys
import tempfile
import threading
import time
import unittest
from pathlib import Path
from unittest import mock

from hermes.controller import DeliveryController
from hermes.dispatcher import NodeDispatcher
from hermes.events import EventBus
from hermes.policy import PolicyEngine, State
from hermes.providers import FakeProvider, ProviderResult
from hermes.router import MultiAgentRouter
from hermes.storage import HermesStore
from hermes.tracker import AsanaTracker, TrackerUnavailable
from hermes.verification import git_out
from hermes.worktree import WorktreeManager
from tests.test_pmo_delivery import DONE, GOOD, NOTES, NOW, TESTS, FakeAsana


class StorageIntegrityAndConcurrencyTests(unittest.TestCase):
    def test_decide_approval_is_immutable_once_finalized(self) -> None:
        store = HermesStore(":memory:")
        self.addCleanup(store.close)
        now = dt.datetime(2026, 12, 26, 12, 0, tzinfo=dt.timezone.utc)

        # 1. Denied approval cannot be flipped to approved.
        j1, _ = store.create_or_get_job(
            project="Demo", node_id="mac", action="file_write", payload={"n": 1}, sensitive=True, state=State.APPROVAL.value
        )
        a1 = store.create_approval(
            job_id=j1["job_id"], action="file_write", project="Demo", device="mac", payload_hash=j1["payload_hash"], now=now
        )
        denied = store.decide_approval(a1["approval_id"], decision="denied", actor="jack", reason="no", now=now)
        self.assertEqual(denied["decision"], "denied")
        attempt_flip = store.decide_approval(a1["approval_id"], decision="approved", actor="mallory", reason="override", now=now)
        self.assertEqual(attempt_flip["decision"], "denied")
        self.assertEqual(attempt_flip["actor"], "jack")
        self.assertEqual(attempt_flip["reason"], "no")
        self.assertEqual(store.get_approval(a1["approval_id"])["decision"], "denied")

        # 2. Approved approval cannot be overwritten to denied or re-attributed.
        j2, _ = store.create_or_get_job(
            project="Demo", node_id="mac", action="file_write", payload={"n": 2}, sensitive=True, state=State.APPROVAL.value
        )
        a2 = store.create_approval(
            job_id=j2["job_id"], action="file_write", project="Demo", device="mac", payload_hash=j2["payload_hash"], now=now
        )
        approved = store.decide_approval(a2["approval_id"], decision="approved", actor="jack", reason="ok", now=now)
        self.assertEqual(approved["decision"], "approved")
        re_denied = store.decide_approval(a2["approval_id"], decision="denied", actor="other", reason="too late", now=now)
        self.assertEqual(re_denied["decision"], "approved")
        self.assertEqual(re_denied["actor"], "jack")

        # 3. Expired approval cannot be overwritten to approved.
        j3, _ = store.create_or_get_job(
            project="Demo", node_id="mac", action="file_write", payload={"n": 3}, sensitive=True, state=State.APPROVAL.value
        )
        a3 = store.create_approval(
            job_id=j3["job_id"], action="file_write", project="Demo", device="mac", payload_hash=j3["payload_hash"], ttl_seconds=60, now=now
        )
        expired = store.decide_approval(a3["approval_id"], decision="approved", actor="jack", now=now + dt.timedelta(minutes=5))
        self.assertEqual(expired["decision"], "expired")
        re_approved = store.decide_approval(a3["approval_id"], decision="approved", actor="jack", now=now)
        self.assertEqual(re_approved["decision"], "expired")

        # 4. An agent actor cannot finalize/lock a pending approval.
        j4, _ = store.create_or_get_job(
            project="Demo", node_id="mac", action="file_write", payload={"n": 4}, sensitive=True, state=State.APPROVAL.value
        )
        a4 = store.create_approval(
            job_id=j4["job_id"], action="file_write", project="Demo", device="mac", payload_hash=j4["payload_hash"], now=now
        )
        agent_try = store.decide_approval(a4["approval_id"], decision="approved", actor="claude", now=now)
        self.assertEqual(agent_try["decision"], "pending")
        human_ok = store.decide_approval(a4["approval_id"], decision="approved", actor="operator", now=now)
        self.assertEqual((human_ok["decision"], human_ok["actor"]), ("approved", "operator"))

    def test_append_audit_concurrent_two_connections_preserves_hash_chain(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            db_path = Path(td) / "concurrent_audit.sqlite"
            s1 = HermesStore(db_path)
            s2 = HermesStore(db_path)
            self.addCleanup(s1.close)
            self.addCleanup(s2.close)

            errors: list[Exception] = []
            start_barrier = threading.Barrier(2)

            def writer(store: HermesStore, tag: str) -> None:
                try:
                    start_barrier.wait(timeout=5)
                    for i in range(40):
                        store.append_audit(
                            event_type="concurrent_event",
                            actor=tag,
                            project="Demo",
                            details={"i": i, "writer": tag},
                        )
                except Exception as exc:
                    errors.append(exc)

            t1 = threading.Thread(target=writer, args=(s1, "proc-a"))
            t2 = threading.Thread(target=writer, args=(s2, "proc-b"))
            t1.start()
            t2.start()
            t1.join(timeout=20)
            t2.join(timeout=20)

            self.assertEqual(errors, [])
            ok, count, chain_errors = s1.verify_audit_chain()
            self.assertTrue(ok, f"Hash chain corrupted under concurrent writers: {chain_errors}")
            self.assertEqual(count, 80)

    def test_secondary_sqlite_indexes_exist(self) -> None:
        store = HermesStore(":memory:")
        self.addCleanup(store.close)
        rows = store._conn.execute("SELECT name, tbl_name, sql FROM sqlite_master WHERE type='index'").fetchall()
        indexes = {r["name"]: (r["tbl_name"], r["sql"] or "") for r in rows}

        expected = {
            "idx_messages_project_id": ("messages", ("project", "id")),
            "idx_checklists_project_seq": ("checklists", ("project", "seq")),
            "idx_jobs_state_node_project_created": ("jobs", ("state", "node_id", "project", "created_at")),
            "idx_approvals_decision_created": ("approvals", ("decision", "created_at")),
            "idx_approvals_job_id": ("approvals", ("job_id",)),
            "idx_traces_started_at": ("traces", ("started_at",)),
            "idx_aeil_attempts_job_iter": ("aeil_attempts", ("job_key", "iteration")),
            "idx_worktrees_project_created": ("worktrees", ("project", "created_at")),
        }
        for idx_name, (table, cols) in expected.items():
            self.assertIn(idx_name, indexes)
            self.assertEqual(indexes[idx_name][0], table)
            for col in cols:
                self.assertIn(col, indexes[idx_name][1])

    def test_set_node_status_preserves_last_seen_when_offline(self) -> None:
        store = HermesStore(":memory:")
        self.addCleanup(store.close)
        store.upsert_node({"node_id": "macbook", "role": "worker", "platform": "macos", "url": "http://127.0.0.1:9999", "online": False})
        online_node = store.set_node_status("macbook", online=True)
        self.assertTrue(online_node["online"])
        seen_ts = online_node["last_seen"]
        self.assertTrue(seen_ts)

        offline_node = store.set_node_status("macbook", online=False, last_error="ConnectionRefusedError")
        self.assertFalse(offline_node["online"])
        self.assertEqual(offline_node["last_seen"], seen_ts)
        self.assertEqual(offline_node["last_error"], "ConnectionRefusedError")


class RemoteDispatcherConcurrencyTests(unittest.TestCase):
    def setUp(self) -> None:
        tmp = tempfile.TemporaryDirectory(ignore_cleanup_errors=True)
        self.addCleanup(tmp.cleanup)
        self.base = Path(tmp.name)
        (self.base / "Demo").mkdir()
        self.db_path = self.base / "hub.sqlite"
        self.store = HermesStore(self.db_path)
        self.addCleanup(self.store.close)
        self.store.upsert_node({"node_id": "mac", "role": "worker", "platform": "macos", "url": "http://worker.local", "online": True})
        self.store.set_node_status("mac", online=True)

    def _dispatcher(self, http_call) -> NodeDispatcher:
        return NodeDispatcher(
            hub_node_id="hub",
            store=self.store,
            policy=PolicyEngine(allowed_roots=[self.base]),
            local_router=MultiAgentRouter(store=self.store, providers={"codex": FakeProvider("codex")}),
            node_auth_token="tok",
            http_call=http_call,
        )

    def test_remote_concurrent_dispatch_claims_atomically_and_posts_once(self) -> None:
        http_calls = 0
        observed_states_mid_http: list[str] = []
        in_flight = threading.Event()
        release = threading.Event()

        def slow_http(method, url, body, headers, timeout):
            nonlocal http_calls
            http_calls += 1
            observed_states_mid_http.append(self.store.get_job(body["job_id"])["state"])
            in_flight.set()
            release.wait(timeout=5)
            return 200, {"ok": True, "evidence": {"checks": {"passed": True, "checks": [{"exit_code": 0}]}}}

        disp = self._dispatcher(slow_http)
        job, _ = self.store.create_or_get_job(
            project="Demo", node_id="mac", action="run_tests", payload={"x": 1}, sensitive=False, state=State.QUEUED.value
        )

        results: list[dict] = []

        def run_first() -> None:
            results.append(disp.dispatch_job(job["job_id"]))

        t1 = threading.Thread(target=run_first)
        t1.start()
        self.assertTrue(in_flight.wait(timeout=5))
        # Second concurrent dispatch while HTTP POST is in flight must be blocked without a second POST.
        res2 = disp.dispatch_job(job["job_id"])
        release.set()
        t1.join(timeout=5)

        self.assertEqual(http_calls, 1)
        self.assertEqual(observed_states_mid_http, [State.RUNNING.value])
        self.assertFalse(res2["dispatched"])
        self.assertTrue(res2["idempotent_replay"])
        self.assertEqual(len(results), 1)
        self.assertTrue(results[0]["dispatched"])
        self.assertEqual(self.store.get_job(job["job_id"])["state"], State.VERIFIED.value)

    def test_remote_crash_mid_http_leaves_running_for_startup_recovery(self) -> None:
        def crash_http(*_args):
            raise KeyboardInterrupt("simulated crash mid-http")

        disp = self._dispatcher(crash_http)
        job, _ = self.store.create_or_get_job(
            project="Demo", node_id="mac", action="run_tests", payload={"x": 2}, sensitive=False, state=State.QUEUED.value
        )
        with self.assertRaises(KeyboardInterrupt):
            disp.dispatch_job(job["job_id"])

        self.assertEqual(self.store.get_job(job["job_id"])["state"], State.RUNNING.value)
        rec = self.store.recover_on_startup()
        self.assertEqual(rec["interrupted_jobs"], 1)
        self.assertEqual(self.store.get_job(job["job_id"])["state"], State.INTERRUPTED.value)

    def test_remote_offline_exception_requeues_job_and_preserves_last_seen(self) -> None:
        seen_before = self.store.get_node("mac")["last_seen"]
        self.assertTrue(seen_before)

        def fail_http(*_args):
            raise ConnectionRefusedError("worker down")

        disp = self._dispatcher(fail_http)
        job, _ = self.store.create_or_get_job(
            project="Demo", node_id="mac", action="run_tests", payload={"x": 3}, sensitive=False, state=State.QUEUED.value
        )
        res = disp.dispatch_job(job["job_id"])
        self.assertFalse(res["dispatched"])
        self.assertTrue(res["queued"])
        self.assertEqual(self.store.get_job(job["job_id"])["state"], State.QUEUED.value)
        node = self.store.get_node("mac")
        self.assertFalse(node["online"])
        self.assertEqual(node["last_seen"], seen_before)


class ControllerIntegrityAndConcurrencyTests(unittest.TestCase):
    def setUp(self) -> None:
        tmp = tempfile.TemporaryDirectory(ignore_cleanup_errors=True)
        self.addCleanup(tmp.cleanup)
        self.home = Path(tmp.name)
        self.repo = self._make_repo("Demo")
        self.asana = FakeAsana()
        self.asana.add("W1", "Recover Demo — run it", "Status: NO-GO.")
        self.asana.add("T1", "Add the adder", NOTES, "W1")
        self.now = NOW
        self.store = HermesStore(self.home / "hermes.sqlite")
        self.addCleanup(self.store.close)

    def _make_repo(self, name: str) -> Path:
        repo = self.home / name
        repo.mkdir()
        git_out(repo, "init", "-b", "main")
        git_out(repo, "config", "user.name", "t")
        git_out(repo, "config", "user.email", "t@t")
        (repo / "README.md").write_text(f"{name}\n")
        git_out(repo, "add", "-A")
        git_out(repo, "-c", "user.name=t", "-c", "user.email=t@t", "commit", "-m", "start")
        return repo

    def _build_controller(self, **over) -> DeliveryController:
        builder = FakeProvider("builder")
        judge = FakeProvider("judge")

        def build_step(prompt, *, project, cwd, timeout, cancel_event):
            (Path(cwd) / "calc.py").write_text(GOOD)
            (Path(cwd) / "tests").mkdir(exist_ok=True)
            (Path(cwd) / "tests/test_calc.py").write_text(TESTS)
            return ProviderResult("builder", True, 0, DONE)

        def review_step(prompt, *, project, cwd, timeout):
            sha = re.search(r"commit ([0-9a-f]{40})", prompt).group(1)
            reply = {
                "reviewed_sha": sha,
                "verdict": "approve",
                "findings": [],
                "criteria": [{"id": i, "met": True, "evidence": "calc.py:2"} for i in ("AC1", "AC2")],
            }
            return ProviderResult("judge", True, 0, json.dumps(reply))

        builder.execute = build_step
        judge.plan = review_step
        judge.capabilities = lambda: type("C", (), {"supports_execute": False})()
        return DeliveryController(**{
            "store": self.store,
            "policy": PolicyEngine(allowed_roots=[self.home]),
            "providers": {"builder": builder, "judge": judge},
            "workstreams": {"W1": "Demo"},
            "tracker": AsanaTracker("P1", token="secret", http=self.asana.http, sleep=lambda _: None),
            "worktrees": WorktreeManager(store=self.store, worktree_root=self.home / "wt"),
            "evidence_root": self.home / "evidence",
            "checks": {"suite": {"argv": [sys.executable, "-m", "unittest", "discover", "-s", "tests"], "protects": ["checks"]}},
            "owner": "hub-a",
            "clock": lambda: self.now,
            **over,
        })

    def test_saved_returns_false_for_empty_outbox_and_sync_does_not_falsely_deliver(self) -> None:
        c = self._build_controller()
        self.assertFalse(c._saved("T1"))

        # Even if state="verified" is present with zero outbox rows (or only a saved CLAIMED row),
        # _sync() must NOT mark it "delivered".
        c.records.claim(task_id="T1", project="Demo", workstream_id="W1", title="Add", contract_hash="h1", paths=["calc.py"])
        c.records.update("T1", state="verified")
        c._sync()
        self.assertEqual(c.records.assignment("T1")["state"], "verified")

        c.records.queue("T1:state:claim-0", "T1", "state", {"State": "CLAIMED"})
        with self.store._lock:
            self.store._conn.execute("UPDATE tracker_outbox SET status='saved' WHERE task_id='T1'")
            self.store._conn.commit()
        self.assertTrue(c._saved("T1"))
        c._sync()
        self.assertEqual(c.records.assignment("T1")["state"], "verified")

    def test_finish_atomically_rolls_back_state_and_outbox_on_mid_commit_fault(self) -> None:
        c = self._build_controller()
        c._repos["Demo"] = self.repo
        c.records.claim(task_id="T1", project="Demo", workstream_id="W1", title="Add", contract_hash="h1", paths=["calc.py"])
        c.records.update("T1", state="running", agent="builder", reviewer="judge", run_id="run-1")

        wt = c.worktrees.create_worktree(project="Demo", repo_path=self.repo, item_id="T1", base_branch="main")
        fake_attempt = type(
            "FakeAttempt",
            (),
            {
                "a": c.records.assignment("T1"),
                "stop": "",
                "runs": lambda self: [{"run_id": "run-1"}],
                "evidence": {
                    "run_id": "run-1",
                    "attempt": 1,
                    "commit_sha": "a" * 40,
                    "stat": "1 file changed",
                    "files": ["calc.py"],
                    "checks": {"suite": {"exit_code": 0, "tests_run": 2}},
                    "review": {"criteria": {"AC1": "calc.py:1"}},
                    "outstanding": [],
                    "same_vendor_review": False,
                },
            },
        )()

        # Add a trigger that aborts the pmo_assignments UPDATE inside _finish()'s transaction.
        with self.store._lock:
            self.store._conn.execute(
                "CREATE TRIGGER fail_verified_update BEFORE UPDATE OF state ON pmo_assignments "
                "WHEN NEW.state='verified' BEGIN SELECT RAISE(ABORT, 'simulated mid-finish crash'); END"
            )
            self.store._conn.commit()
        try:
            with self.assertRaises(sqlite3.IntegrityError):
                c._finish(fake_attempt, {"status": "verified", "attempt_id": "att-1", "manifest_sha256": "deadbeef"}, wt)
        finally:
            with self.store._lock:
                self.store._conn.execute("DROP TRIGGER IF EXISTS fail_verified_update")
                self.store._conn.commit()

        # Both state and outbox inserts must have rolled back together.
        self.assertEqual(c.records.assignment("T1")["state"], "running")
        self.assertEqual(c.records.outbox("T1"), [])

    def test_per_project_checks_do_not_clobber_across_projects(self) -> None:
        repo_a = self._make_repo("ProjA")
        repo_b = self._make_repo("ProjB")
        (repo_a / "acceptance").mkdir()
        (repo_a / "acceptance/alpha_check.py").write_text("assert True\n")
        git_out(repo_a, "add", "-A")
        git_out(repo_a, "commit", "-m", "alpha check")

        (repo_b / "acceptance").mkdir()
        (repo_b / "acceptance/beta_check.py").write_text("assert True\n")
        git_out(repo_b, "add", "-A")
        git_out(repo_b, "commit", "-m", "beta check")

        c = self._build_controller(workstreams={"W1": "ProjA", "W2": "ProjB"}, acceptance_folder="acceptance")
        c._find_checks(repo_a, project="ProjA")
        c._find_checks(repo_b, project="ProjB")

        checks_a = c._checks_for("ProjA")
        checks_b = c._checks_for("ProjB")
        self.assertIn("alpha", checks_a)
        self.assertNotIn("beta", checks_a)
        self.assertIn("beta", checks_b)
        self.assertNotIn("alpha", checks_b)
        # Base self.checks remains clean and readable.
        self.assertIn("suite", c.checks)
        self.assertNotIn("alpha", c.checks)
        self.assertNotIn("beta", c.checks)

    def test_deliver_handles_tracker_error_on_post_claim_get(self) -> None:
        c = self._build_controller()
        real_get = c.tracker.get
        call_count = 0

        def flaky_get(task_id: str):
            nonlocal call_count
            call_count += 1
            # First two gets happen inside set_state() confirmation; fail the third get in _deliver() line 532.
            if call_count >= 3:
                raise TrackerUnavailable("transient 503 during claim verification")
            return real_get(task_id)

        with mock.patch.object(c.tracker, "get", side_effect=flaky_get):
            out = c.tick("Demo", repo_path=self.repo, device="mac")
        self.assertEqual(out["status"], "claim_pending")
        self.assertEqual(out["task_id"], "T1")

    def test_audit_passes_cancel_event_to_reviewer_plan_when_supported(self) -> None:
        c = self._build_controller()
        received_cancel: list[threading.Event | None] = []

        def cancellable_plan(prompt, *, project, cwd=".", timeout=60, context="", cancel_event=None):
            received_cancel.append(cancel_event)
            c.cancel("T1", actor="operator")
            self.assertIsNotNone(cancel_event)
            self.assertTrue(cancel_event.wait(timeout=5))
            return ProviderResult("judge", False, 130, "", error="cancelled", cancelled=True)

        c.providers["judge"].plan = cancellable_plan
        out = c.tick("Demo", repo_path=self.repo, device="mac")
        self.assertEqual(out["status"], "cancelled")
        self.assertEqual(len(received_cancel), 1)
        self.assertIsInstance(received_cancel[0], threading.Event)
        self.assertFalse(self.asana.tasks["T1"]["completed"])


class EventBusHardeningTests(unittest.TestCase):
    def test_evicted_slow_subscriber_exits_cleanly_without_keepalive_loop(self) -> None:
        bus = EventBus(max_queue_size=2, replay_buffer_size=20)
        gen = bus.subscribe(max_events=None, timeout=10.0)
        self.assertEqual(next(gen), ": connected\n\n")

        for i in range(5):
            bus.publish("job_updated", {"seq": i})

        t0 = time.monotonic()
        frames = list(gen)
        elapsed = time.monotonic() - t0

        self.assertLess(elapsed, 2.0, "Evicted subscriber blocked waiting on keepalive timeout")
        self.assertFalse(any("keepalive" in f for f in frames))
        self.assertEqual(len(frames), 2)
        self.assertIn("id: 1\n", frames[0])
        self.assertIn("id: 2\n", frames[1])

    def test_event_type_sanitizes_crlf_in_sse_frames(self) -> None:
        bus = EventBus()
        env = bus.publish("job_updated\r\nevent: spoofed\ndata: injected", {"k": "v"})
        self.assertNotIn("\r", env["event"])
        self.assertNotIn("\n", env["event"])
        frames = bus.replay_since(0)
        self.assertEqual(len(frames), 1)
        lines = frames[0].strip().split("\n")
        self.assertEqual(len(lines), 3, f"Injected extra SSE lines: {lines}")
        self.assertTrue(lines[0].startswith("id: "))
        self.assertTrue(lines[1].startswith("event: "))
        self.assertNotIn("\r", lines[1])
        self.assertTrue(lines[2].startswith("data: "))


if __name__ == "__main__":
    unittest.main()
