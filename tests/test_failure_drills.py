"""Automated Failure-Recovery Drills proving Architecture Verification Gates 1-5 & ROADMAP drills."""

from __future__ import annotations

import datetime as dt
import tempfile
import unittest
from pathlib import Path

from hermes.dispatcher import NodeDispatcher
from hermes.policy import PolicyEngine, State
from hermes.providers import FakeProvider, ProviderResult
from hermes.router import MultiAgentRouter
from hermes.storage import HermesStore
from hermes.worker import create_worker_app
from tests.test_voice_ntfy_github_e2e import _LiveASGI


class FailureRecoveryDrillsTests(unittest.TestCase):
    def test_drill_1_denied_or_expired_approval_produces_zero_dispatch(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            base = Path(td)
            (base / "Projects" / "Demo").mkdir(parents=True)
            worker_store = HermesStore(base / "w.sqlite")
            hub_store = HermesStore(base / "h.sqlite")
            now = [dt.datetime(2026, 12, 21, 12, 0, tzinfo=dt.timezone.utc)]

            worker_app = create_worker_app(
                node_id="macbook",
                store=worker_store,
                allowed_roots=[base / "Projects"],
                providers={"codex": FakeProvider("codex")},
                auth_token="tok",
                clock=lambda: now[0],
            )
            with _LiveASGI(worker_app) as worker_srv:
                hub_store.upsert_node({"node_id": "macbook", "role": "worker", "platform": "macos", "url": worker_srv.url, "online": True})
                policy = PolicyEngine(allowed_roots=[base / "Projects"], authorized_devices={"mac-studio", "macbook"})
                router = MultiAgentRouter(providers={"codex": FakeProvider("codex")}, store=hub_store)
                disp = NodeDispatcher(
                    hub_node_id="mac-studio",
                    store=hub_store,
                    policy=policy,
                    local_router=router,
                    node_auth_token="tok",
                    clock=lambda: now[0],
                )

                # Denied approval -> zero dispatch
                sub1 = disp.submit_scoped_job(project="Demo", node_id="macbook", action="file_write", payload={"f": "a"}, approval_ttl_seconds=60)
                self.assertEqual(sub1["job"]["state"], State.APPROVAL.value)
                hub_store.decide_approval(sub1["approval"]["approval_id"], decision="denied", actor="jack", now=now[0])
                res1 = disp.dispatch_job(sub1["job"]["job_id"])
                self.assertFalse(res1["dispatched"])
                self.assertEqual(res1["job"]["state"], State.DENIED.value)
                self.assertEqual(worker_app.state.side_effect_counter, 0)

                # Expired approval -> zero dispatch
                sub2 = disp.submit_scoped_job(project="Demo", node_id="macbook", action="file_write", payload={"f": "b"}, approval_ttl_seconds=60)
                hub_store.decide_approval(sub2["approval"]["approval_id"], decision="approved", actor="jack", now=now[0])
                now[0] = now[0] + dt.timedelta(minutes=5)  # advance past expiry
                res2 = disp.dispatch_job(sub2["job"]["job_id"])
                self.assertFalse(res2["dispatched"])
                self.assertEqual(res2["job"]["state"], State.EXPIRED.value)
                self.assertEqual(worker_app.state.side_effect_counter, 0)

            worker_store.close()
            hub_store.close()

    def test_drill_2_offline_node_disconnect_queues_and_revalidates_on_reconnect(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            base = Path(td)
            (base / "Projects" / "Demo").mkdir(parents=True)
            hub_store = HermesStore(base / "h.sqlite")
            worker_store = HermesStore(base / "w.sqlite")
            now = [dt.datetime(2026, 12, 21, 12, 0, tzinfo=dt.timezone.utc)]

            # Point macbook to a closed port first (simulates offline worker)
            hub_store.upsert_node({"node_id": "macbook", "role": "worker", "platform": "macos", "url": "http://127.0.0.1:9", "online": False})
            policy = PolicyEngine(allowed_roots=[base / "Projects"], authorized_devices={"mac-studio", "macbook"})
            router = MultiAgentRouter(providers={"codex": FakeProvider("codex")}, store=hub_store)
            disp = NodeDispatcher(
                hub_node_id="mac-studio",
                store=hub_store,
                policy=policy,
                local_router=router,
                node_auth_token="tok",
                clock=lambda: now[0],
            )

            # Offline chat turn stays queued, never falsely succeeds or switches to hub
            turn_off = disp.forward_chat_turn(node_id="macbook", message="status", project="Demo")
            self.assertFalse(turn_off["ok"])
            self.assertEqual(turn_off["status"], State.QUEUED.value)

            # Two sensitive jobs queued while offline: one short TTL (will expire), one long TTL (stays valid)
            j_short = disp.submit_scoped_job(project="Demo", node_id="macbook", action="file_write", payload={"x": 1}, approval_ttl_seconds=60)
            hub_store.decide_approval(j_short["approval"]["approval_id"], decision="approved", actor="jack", now=now[0])
            disp.dispatch_job(j_short["job"]["job_id"])
            self.assertEqual(hub_store.get_job(j_short["job"]["job_id"])["state"], State.QUEUED.value)

            j_long = disp.submit_scoped_job(project="Demo", node_id="macbook", action="file_write", payload={"x": 2}, approval_ttl_seconds=3600)
            hub_store.decide_approval(j_long["approval"]["approval_id"], decision="approved", actor="jack", now=now[0])
            disp.dispatch_job(j_long["job"]["job_id"])
            self.assertEqual(hub_store.get_job(j_long["job"]["job_id"])["state"], State.QUEUED.value)

            # Advance time 10 minutes so j_short expires while j_long stays valid, then bring worker online
            now[0] = now[0] + dt.timedelta(minutes=10)
            worker_app = create_worker_app(
                node_id="macbook",
                store=worker_store,
                allowed_roots=[base / "Projects"],
                providers={"codex": FakeProvider("codex")},
                auth_token="tok",
                clock=lambda: now[0],
            )
            with _LiveASGI(worker_app) as worker_srv:
                hub_store.upsert_node({"node_id": "macbook", "role": "worker", "platform": "macos", "url": worker_srv.url, "online": False})
                flushed = disp.flush_queued_for_node("macbook")
                self.assertTrue(flushed["online"])
                # Short-TTL job rejected as expired without running; long-TTL job ran, but an agent reply is not proof
                self.assertEqual(hub_store.get_job(j_short["job"]["job_id"])["state"], State.EXPIRED.value)
                self.assertEqual(hub_store.get_job(j_long["job"]["job_id"])["state"], State.UNVERIFIED.value)
                # Note: turn_off was also queued as low-risk chat_read, so worker ran j_long + turn_off (never j_short!)
                self.assertIsNone(worker_store.get_job(j_short["job"]["job_id"]))
                self.assertIsNotNone(worker_store.get_job(j_long["job"]["job_id"]))

            worker_store.close()
            hub_store.close()

    def test_drill_3_duplicate_dispatch_id_never_causes_second_side_effect(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            base = Path(td)
            (base / "Projects" / "Demo").mkdir(parents=True)
            hub_store = HermesStore(base / "h.sqlite")
            worker_store = HermesStore(base / "w.sqlite")
            worker_app = create_worker_app(
                node_id="macbook",
                store=worker_store,
                allowed_roots=[base / "Projects"],
                providers={"codex": FakeProvider("codex")},
                auth_token="tok",
            )
            with _LiveASGI(worker_app) as worker_srv:
                hub_store.upsert_node({"node_id": "macbook", "role": "worker", "platform": "macos", "url": worker_srv.url, "online": True})
                policy = PolicyEngine(allowed_roots=[base / "Projects"], authorized_devices={"mac-studio", "macbook"})
                router = MultiAgentRouter(providers={"codex": FakeProvider("codex")}, store=hub_store)
                disp = NodeDispatcher(hub_node_id="mac-studio", store=hub_store, policy=policy, local_router=router, node_auth_token="tok")

                r1 = disp.submit_scoped_job(project="Demo", node_id="macbook", action="chat_read", payload={"message": "check"}, idempotency_key="idem-1")
                self.assertTrue(r1["dispatched"])
                self.assertEqual(worker_app.state.side_effect_counter, 1)

                # Duplicate submission with same idempotency_key -> zero second side effect
                r2 = disp.submit_scoped_job(project="Demo", node_id="macbook", action="chat_read", payload={"message": "check"}, idempotency_key="idem-1")
                self.assertTrue(r2["idempotent_replay"])
                self.assertEqual(worker_app.state.side_effect_counter, 1)

                # Direct worker replay with exact same job_id -> zero second side effect
                status, body = disp.http_call(
                    "POST",
                    f"{worker_srv.url}/jobs/execute",
                    {"job_id": r1["job"]["job_id"], "action": "chat_read", "project": "Demo", "payload": {"message": "check"}},
                    {"Authorization": "Bearer tok"},
                    10,
                )
                self.assertEqual(status, 200)
                self.assertTrue(body["idempotent_replay"])
                self.assertEqual(worker_app.state.side_effect_counter, 1)

            worker_store.close()
            hub_store.close()

    def test_drill_4_quota_exhaustion_survives_restart_and_fails_over(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            db_path = Path(td) / "quota.sqlite"
            store1 = HermesStore(db_path)
            p_claude = FakeProvider(
                "claude",
                handler=lambda _m, _p, _pr: ProviderResult("claude", False, 429, "", "HTTP 429 quota exceeded", quota_exhausted=True),
            )
            p_local = FakeProvider("local")
            r1 = MultiAgentRouter(providers={"claude": p_claude, "local": p_local}, store=store1)
            out1 = r1.dispatch_turn(message="@claude draft summary", project="Demo")
            self.assertTrue(out1["ok"])
            self.assertEqual(out1["agents"], ["local"])
            store1.close()

            # Reopen store after simulated hub restart: claude remains marked exhausted until cooldown or reset!
            store2 = HermesStore(db_path)
            try:
                self.assertIn("claude", store2.exhausted_agents())
                r2 = MultiAgentRouter(providers={"claude": p_claude, "local": p_local}, store=store2)
                out2 = r2.dispatch_turn(message="draft summary", project="Demo")
                self.assertTrue(out2["ok"])
                self.assertEqual(out2["agents"], ["local"])
                ok_chain, _, errs = store2.verify_audit_chain()
                self.assertTrue(ok_chain, errs)
            finally:
                store2.close()

    def test_drill_5_mid_run_restart_recovers_without_blind_replay(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            db_path = Path(td) / "crash.sqlite"
            store1 = HermesStore(db_path)
            job, _ = store1.create_or_get_job(
                project="Demo",
                node_id="mac-studio",
                action="file_write",
                payload={"file": "x.py"},
                sensitive=True,
                state=State.RUNNING.value,
            )
            store1.save_heartbeat_state(
                {
                    "project": "Demo",
                    "enabled": True,
                    "active_job_id": job["job_id"],
                    "consecutive_failures": 0,
                    "last_blocker": "",
                    "checkpoint": {"stage": "executing"},
                }
            )
            store1.close()

            # Hub restarts after crash -> running job marked interrupted; Heartbeat surfaces blocker ONCE and never replays!
            store2 = HermesStore(db_path)
            try:
                rec = store2.recover_on_startup()
                self.assertEqual(rec["interrupted_jobs"], 1)
                self.assertEqual(store2.get_job(job["job_id"])["state"], State.INTERRUPTED.value)

                worker = FakeProvider("codex")
                reviewer = FakeProvider("claude")
                from hermes.heartbeat import HeartbeatScheduler

                hb = HeartbeatScheduler(
                    store=store2,
                    policy=PolicyEngine(authorized_devices={"mac-studio"}),
                    worker_provider=worker,
                    reviewer_provider=reviewer,
                    scheduler_enabled=True,
                )
                t1 = hb.tick("Demo")
                self.assertEqual(t1["status"], "blocked_stalled")
                self.assertTrue(t1["notified"])
                self.assertEqual(len(worker.calls), 0)  # Zero blind replay!

                t2 = hb.tick("Demo")
                self.assertEqual(t2["status"], "blocked_stalled")
                self.assertFalse(t2["notified"])
                self.assertEqual(len(worker.calls), 0)
            finally:
                store2.close()

    def test_drill_6_timeout_and_empty_evidence_never_become_success(self) -> None:
        store = HermesStore(":memory:")
        try:
            timeout_prov = FakeProvider(
                "codex",
                handler=lambda _m, _p, _pr: ProviderResult("codex", False, 124, "", "timed out after 10s"),
            )
            empty_prov = FakeProvider(
                "claude",
                handler=lambda _m, _p, _pr: ProviderResult("claude", True, 0, "   ", ""),
            )
            router = MultiAgentRouter(providers={"codex": timeout_prov, "claude": empty_prov}, store=store)
            r_to = router.dispatch_turn(message="@codex run slow task", project="Demo")
            self.assertFalse(r_to["ok"])
            self.assertEqual(r_to["status"], "failed")

            r_empty = router.dispatch_turn(message="@claude do work", project="Demo")
            self.assertFalse(r_empty["ok"])
            self.assertEqual(r_empty["status"], "failed")
        finally:
            store.close()


if __name__ == "__main__":
    unittest.main()
