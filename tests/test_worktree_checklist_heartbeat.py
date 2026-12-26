"""Tests for real git worktree isolation, parallel checklist execution, and Heartbeat pilot guarantees."""

from __future__ import annotations

import datetime as dt
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path
from unittest import mock

from hermes import worktree as worktree_module
from hermes.checklist import ChecklistEngine
from hermes.heartbeat import HeartbeatScheduler
from hermes.policy import PolicyEngine, State
from hermes.providers import FakeProvider, ProviderResult
from hermes.router import MultiAgentRouter
from hermes.storage import HermesStore
from hermes.worktree import WorktreeManager


def _init_git_repo(repo_dir: Path) -> None:
    repo_dir.mkdir(parents=True, exist_ok=True)
    for cmd in (
        ["git", "init", "-b", "main"],
        ["git", "config", "user.email", "hermes-test@example.invalid"],
        ["git", "config", "user.name", "Hermes Test"],
    ):
        subprocess.run(cmd, cwd=str(repo_dir), check=True, capture_output=True)
    (repo_dir / "README.md").write_text("# Demo\n", encoding="utf-8")
    subprocess.run(["git", "add", "README.md"], cwd=str(repo_dir), check=True, capture_output=True)
    subprocess.run(["git", "commit", "-m", "initial"], cwd=str(repo_dir), check=True, capture_output=True)


class WorktreeChecklistHeartbeatTests(unittest.TestCase):
    def test_worktree_approve_and_merge_and_discard(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            base = Path(td)
            repo = base / "Projects" / "Demo"
            _init_git_repo(repo)
            store = HermesStore(base / "hermes.sqlite")
            policy = PolicyEngine(allowed_roots=[base / "Projects"], authorized_devices={"mac-studio"})
            wtm = WorktreeManager(store=store, worktree_root=base / "worktrees")
            try:
                # 1. Create worktree, edit file, verify main is untouched
                wt = wtm.create_worktree(project="Demo", repo_path=repo, item_id="chk-1")
                (Path(wt["path"]) / "feature.txt").write_text("hello worktree\n", encoding="utf-8")
                self.assertFalse((repo / "feature.txt").exists())

                # 2. Run operator-configured passing check
                checked = wtm.inspect_and_check(
                    wt["worktree_id"],
                    check_commands=[[sys.executable, "-c", "print('checks ok')"]],
                    commit_message="Add feature",
                )
                self.assertEqual(checked["status"], "ready_for_approval")

                # 3. Merge blocked without valid human approval
                job, _ = store.create_or_get_job(
                    project="Demo", node_id="mac-studio", action="worktree_merge", payload={"wt": wt["worktree_id"]}, sensitive=True, state=State.APPROVAL.value
                )
                with self.assertRaises(PermissionError):
                    wtm.approve_and_merge(wt["worktree_id"], repo_path=repo, job=job, approval=None, policy_engine=policy)

                # 4. Approve by human operator -> merge succeeds and cleans up worktree
                apr = store.create_approval(
                    job_id=job["job_id"], action="worktree_merge", project="Demo", device="mac-studio", payload_hash=job["payload_hash"]
                )
                approved = store.decide_approval(apr["approval_id"], decision="approved", actor="jack")
                merged = wtm.approve_and_merge(wt["worktree_id"], repo_path=repo, job=job, approval=approved, policy_engine=policy)
                self.assertEqual(merged["status"], "merged")
                self.assertTrue((repo / "feature.txt").exists())
                self.assertFalse(Path(wt["path"]).exists())

                # 5. Discard removes isolated worktree without modifying main
                wt2 = wtm.create_worktree(project="Demo", repo_path=repo, item_id="chk-2")
                (Path(wt2["path"]) / "bad.txt").write_text("discard me\n", encoding="utf-8")
                discarded = wtm.discard(wt2["worktree_id"], repo_path=repo, actor="jack")
                self.assertEqual(discarded["status"], "discarded")
                self.assertFalse((repo / "bad.txt").exists())
                self.assertFalse(Path(wt2["path"]).exists())
            finally:
                store.close()

    def _ready_to_merge(self):
        """An approved worktree whose work is checked but not committed yet."""
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        base = Path(tmp.name)
        repo = base / "Projects" / "Demo"
        _init_git_repo(repo)
        store = HermesStore(base / "hermes.sqlite")
        self.addCleanup(store.close)
        policy = PolicyEngine(allowed_roots=[base / "Projects"], authorized_devices={"mac-studio"})
        wtm = WorktreeManager(store=store, worktree_root=base / "worktrees")
        wt = wtm.create_worktree(project="Demo", repo_path=repo)
        work = Path(wt["path"]) / "feature.txt"
        work.write_text("the only copy\n", encoding="utf-8")
        wtm.inspect_and_check(wt["worktree_id"], check_commands=[[sys.executable, "-c", "pass"]])
        job, _ = store.create_or_get_job(project="Demo", node_id="mac-studio", action="worktree_merge", payload={"wt": wt["worktree_id"]},
                                         sensitive=True, state=State.APPROVAL.value)
        apr = store.create_approval(job_id=job["job_id"], action="worktree_merge", project="Demo", device="mac-studio", payload_hash=job["payload_hash"])
        approval = store.decide_approval(apr["approval_id"], decision="approved", actor="jack")

        def merge():
            return wtm.approve_and_merge(wt["worktree_id"], repo_path=repo, job=job, approval=approval, policy_engine=policy)

        return repo, store, wt, work, merge

    def _assert_nothing_lost(self, repo, store, wt, work) -> None:
        self.assertEqual(work.read_text(encoding="utf-8"), "the only copy\n")
        self.assertFalse((repo / "feature.txt").exists())
        self.assertNotEqual(store.get_worktree(wt["worktree_id"])["status"], "merged")
        branch = subprocess.run(["git", "rev-parse", "--verify", wt["branch"]], cwd=repo, capture_output=True)
        self.assertEqual(branch.returncode, 0)

    def test_a_rejected_commit_stops_the_merge_and_keeps_the_work(self) -> None:
        repo, store, wt, work, merge = self._ready_to_merge()
        real = worktree_module._run_git

        def reject_commit(cwd, *args, **kw):
            if args and args[0] == "commit":
                return subprocess.CompletedProcess(args, 1, "", "lint failed\n")
            return real(cwd, *args, **kw)

        with mock.patch.object(worktree_module, "_run_git", reject_commit), self.assertRaisesRegex(ValueError, "lint failed"):
            merge()
        self._assert_nothing_lost(repo, store, wt, work)
        # Once the cause is fixed, the same approval still works
        self.assertEqual(merge()["status"], "merged")
        self.assertEqual((repo / "feature.txt").read_text(encoding="utf-8"), "the only copy\n")

    def test_any_failing_git_step_keeps_the_work(self) -> None:
        real = worktree_module._run_git
        steps = {
            "status in the worktree": lambda cwd, args, wt: args[0] == "status" and str(cwd) == wt["path"],
            "add": lambda cwd, args, wt: args[0] == "add",
            "status in the project": lambda cwd, args, wt: args[0] == "status" and str(cwd) != wt["path"],
        }
        for name, matches in steps.items():
            with self.subTest(step=name):
                repo, store, wt, work, merge = self._ready_to_merge()

                def flaky(cwd, *args, **kw):
                    if matches(cwd, args, wt):
                        return subprocess.CompletedProcess(args, 128, "", "fatal: broken")
                    return real(cwd, *args, **kw)

                with mock.patch.object(worktree_module, "_run_git", flaky), self.assertRaisesRegex((RuntimeError, ValueError), "fatal: broken"):
                    merge()
                self._assert_nothing_lost(repo, store, wt, work)

    def test_work_is_kept_when_the_commit_leaves_some_of_it_out(self) -> None:
        repo, store, wt, work, merge = self._ready_to_merge()
        real = worktree_module._run_git

        def partial_commit(cwd, *args, **kw):
            if args and args[0] == "commit":
                (Path(cwd) / "other.txt").write_text("other\n", encoding="utf-8")
                real(cwd, "add", "other.txt")
                real(cwd, "rm", "-q", "--cached", "feature.txt")
            return real(cwd, *args, **kw)

        with mock.patch.object(worktree_module, "_run_git", partial_commit), self.assertRaisesRegex(ValueError, "left out"):
            merge()
        self._assert_nothing_lost(repo, store, wt, work)

    def test_the_copy_is_deleted_only_if_the_project_really_has_the_work(self) -> None:
        repo, store, wt, work, merge = self._ready_to_merge()
        real = worktree_module._run_git

        def hollow(cwd, *args, **kw):
            if args[0] == "merge":
                return subprocess.CompletedProcess(args, 0, "", "")
            return real(cwd, *args, **kw)

        with mock.patch.object(worktree_module, "_run_git", hollow), self.assertRaisesRegex(RuntimeError, "does not contain"):
            merge()
        self._assert_nothing_lost(repo, store, wt, work)

    def test_parallel_checklists_and_trusted_check_enforcement(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            base = Path(td)
            repo = base / "Projects" / "Demo"
            _init_git_repo(repo)
            store = HermesStore(base / "hermes.sqlite")
            wtm = WorktreeManager(store=store, worktree_root=base / "worktrees")
            router = MultiAgentRouter(providers={"codex": FakeProvider("codex"), "claude": FakeProvider("claude")}, store=store)
            engine = ChecklistEngine(
                store=store,
                router=router,
                worktrees=wtm,
                project_checks={"Demo": [[sys.executable, "-c", "import pathlib; assert pathlib.Path('README.md').exists()"]]},
            )
            try:
                items = engine.add_items(
                    "Demo",
                    items=[
                        {"title": "Task A", "agent": "codex"},
                        {"title": "Task B", "agent": "claude"},
                        {"title": "Task C", "agent": "auto"},
                    ],
                )

                # Each parallel item writes its own file into its own isolated worktree without colliding
                def write_marker(wt_path: Path, item: dict) -> None:
                    (wt_path / f"{item['id']}.marker").write_text("ok", encoding="utf-8")

                res = engine.run_parallel("Demo", repo_path=repo, max_workers=3, on_worktree_ready=write_marker)
                self.assertEqual(res["ran"], 3)
                self.assertEqual(res["verified"], 3)
                worktree_paths = {r["worktree"]["path"] for r in res["results"]}
                self.assertEqual(len(worktree_paths), 3)

                # Failing trusted check NEVER marks item verified even when agent claims success
                bad_item = engine.add_items("Demo", title="Must fail check", agent="codex")[0]
                bad_res = engine.run_item(
                    "Demo",
                    bad_item["id"],
                    repo_path=repo,
                    check_commands=[[sys.executable, "-c", "import sys; sys.exit(1)"]],
                )
                self.assertFalse(bad_res["verified"])
                self.assertEqual(bad_res["item"]["status"], "failed")
            finally:
                store.close()

    def test_heartbeat_pilot_guarantees_fake_clock_and_adapters(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            base = Path(td)
            store = HermesStore(base / "hb.sqlite")
            policy = PolicyEngine(authorized_devices={"mac-studio"})
            notifications: list[tuple[str, dict]] = []
            now = dt.datetime(2026, 12, 21, 10, 0, tzinfo=dt.timezone.utc)
            worker = FakeProvider("codex")
            verdict = {"value": '{"verdict": "approve"}'}
            reviewer = FakeProvider("claude", handler=lambda _m, _p, _proj: ProviderResult("claude", True, 0, verdict["value"]))
            checks = {"value": (True, "1 of 1 checks passed")}
            hb = HeartbeatScheduler(
                store=store,
                policy=policy,
                worker_provider=worker,
                reviewer_provider=reviewer,
                scheduler_enabled=False,
                clock=lambda: now,
                notify_fn=lambda k, p: (notifications.append((k, p)) or True),
                check_fn=lambda _repo: checks["value"],
            )
            try:
                store.add_checklist_item(project="Pilot", title="Run low-risk check", agent="codex")
                # Off by default
                self.assertEqual(hb.tick("Pilot")["status"], "disabled")

                # Enable global + project opt-in -> verifies low-risk item and notifies once
                hb.scheduler_enabled = True
                hb.set_project_enabled("Pilot", True)
                r1 = hb.tick("Pilot", repo_path=base, action="run_tests")
                self.assertEqual(r1["status"], "verified")
                self.assertTrue(r1["notified"])
                self.assertEqual(r1["reviewer"], "claude")

                # Subsequent idle tick is completely silent
                r2 = hb.tick("Pilot", repo_path=base, action="run_tests")
                self.assertEqual(r2["status"], "idle")
                self.assertFalse(r2["notified"])
                self.assertEqual(len(notifications), 1)

                # Sensitive action holds for human approval & notifies once (silent on repeat tick)
                store.add_checklist_item(project="Pilot", title="Merge PR", agent="codex")
                r3 = hb.tick("Pilot", repo_path=base, action="worktree_merge")
                self.assertEqual(r3["status"], "awaiting_approval")
                self.assertTrue(r3["notified"])
                r4 = hb.tick("Pilot", repo_path=base, action="worktree_merge")
                self.assertEqual(r4["status"], "awaiting_approval")
                self.assertFalse(r4["notified"])

                # Two-fix stop on failing worker without weakening tests
                failing_worker = FakeProvider(
                    "codex",
                    handler=lambda m, _p, _proj: (
                        ProviderResult(agent="codex", ok=True, exit_code=0, output="plan ready")
                        if m == "plan"
                        else ProviderResult(agent="codex", ok=False, exit_code=1, output="", error="tests red")
                    ),
                )
                hb2 = HeartbeatScheduler(
                    store=store,
                    policy=policy,
                    worker_provider=failing_worker,
                    reviewer_provider=reviewer,
                    scheduler_enabled=True,
                    clock=lambda: now,
                    notify_fn=lambda k, p: (notifications.append((k, p)) or True),
                    check_fn=lambda _repo: checks["value"],
                )
                hb2.set_project_enabled("FailProj", True)
                store.add_checklist_item(project="FailProj", title="Fix flaky build", agent="codex")
                self.assertEqual(hb2.tick("FailProj", repo_path=base, action="run_tests")["status"], "retry_scheduled")
                self.assertEqual(hb2.tick("FailProj", repo_path=base, action="run_tests")["status"], "stopped_two_fix_limit")
                # Repeat tick stays stopped and silent
                r_repeat = hb2.tick("FailProj", repo_path=base, action="run_tests")
                self.assertEqual(r_repeat["status"], "stopped_two_fix_limit")
                self.assertFalse(r_repeat["notified"])

                # A confident reply never verifies anything: no checks, a red check, a rejection and silence all fail
                def outcome(project: str) -> str:
                    hb.set_project_enabled(project, True)
                    store.add_checklist_item(project=project, title="Claimed done", agent="codex")
                    status = hb.tick(project, repo_path=base, action="run_tests")["status"]
                    self.assertNotEqual(store.list_checklist(project)[0]["status"], "verified")
                    return status

                verdict["value"] = '{"verdict": "reject", "reason": "tests prove nothing"}'
                self.assertEqual(outcome("Rejected"), "retry_scheduled")
                verdict["value"] = "Looks great to me!"
                self.assertEqual(outcome("NoVerdict"), "retry_scheduled")
                verdict["value"] = '{"verdict": "approve"}'
                checks["value"] = (False, "0 of 1 checks passed")
                self.assertEqual(outcome("RedCheck"), "retry_scheduled")
                hb.check_fn = None
                self.assertEqual(outcome("NoChecks"), "blocked_no_checks")
            finally:
                store.close()


if __name__ == "__main__":
    unittest.main()
