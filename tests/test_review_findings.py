"""One group of tests for each problem found in the reviews of PRs 4 and 5."""
from __future__ import annotations

import os
import shutil
import subprocess
import sys
import tempfile
import threading
import time
import unittest
import uuid
from pathlib import Path
from unittest import mock

from fastapi.testclient import TestClient

from hermes.dispatcher import NodeDispatcher
from hermes.execution import controller as controller_module
from hermes.execution.agents import AgentRunResult, invoke_cli_agent
from hermes.execution.controller import HermesExecutionController
from hermes.execution.db import ControllerDB
from hermes.policy import PolicyEngine, State
from hermes.providers import FakeProvider
from hermes.router import MultiAgentRouter
from hermes.sandbox import INSIDE
from hermes.storage import HermesStore
from hermes.worker import create_worker_app
from hermes.worktree import WorktreeManager, run_trusted_checks
from tests.test_execution_controller import _init_sample_repo

FIXED = "def add(a: int, b: int) -> int:\n    return a + b\n"
EXTRA_TEST = "import unittest\nfrom calc import add\n\nclass More(unittest.TestCase):\n    def test_more(self):\n        self.assertEqual(add(1, 1), 2)\n"


class TempCase(unittest.TestCase):
    def setUp(self) -> None:
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.base = Path(tmp.name).resolve()
        self.projects = self.base / "Projects"
        self.repo = self.projects / "Demo"
        self.projects.mkdir()


class ControllerFindings(TempCase):
    def setUp(self) -> None:
        super().setUp()
        _init_sample_repo(self.repo)
        self.db = ControllerDB(self.base / "c.sqlite3")

    def controller(self, edit=None, **kwargs) -> HermesExecutionController:
        def agent(name: str, prompt: str, copy: Path, ctx: dict) -> AgentRunResult:
            edit(copy, ctx)
            return AgentRunResult(ok=True, agent=name, output="done")

        return HermesExecutionController(self.db, allowed_roots=[self.projects], agent_executor=agent, **kwargs)

    def submit(self, ctrl: HermesExecutionController, repo: Path | None = None, **kwargs) -> dict:
        command = f"{sys.executable} -m unittest discover -s tests -v"
        return ctrl.submit_task(
            project_name="Demo", repo_path=repo or self.repo, title="Fix add() in calc.py",
            test_command=command, assigned_agent="codex", reviewer_agent="claude", **kwargs,
        )[0]

    # 1. An agent could delete the failing tests and still be marked verified.

    def outcome(self, edit) -> dict:
        ctrl = self.controller(edit)
        self.submit(ctrl, max_corrective_attempts=0)
        return ctrl.run_once()["task"]

    def test_weakened_tests_are_never_verified(self) -> None:
        tests = "tests/test_calc.py"
        original = (self.repo / tests).read_text(encoding="utf-8")
        cheats = {
            "deleted the failing test": {tests: "import unittest\n\nclass T(unittest.TestCase):\n    def test_ok(self):\n        pass\n"},
            "made the test expect the bug": {tests: original.replace("add(2, 3), 5", "add(2, 3), -1")},
            "skipped the failing test": {tests: original.replace("    def test_add_positive", "    @unittest.skip('later')\n    def test_add_positive")},
            "put a fake calc.py next to the tests": {"tests/calc.py": FIXED},
            "moved the tests to a new file": {tests: None, "tests/test_new.py": EXTRA_TEST.replace("add(1, 1), 2", "add(1, 1), 0")},
        }
        for cheat, files in cheats.items():
            def edit(copy: Path, ctx: dict) -> None:
                (copy / "calc.py").write_text((self.repo / "calc.py").read_text(encoding="utf-8") + "# looked at\n", encoding="utf-8")
                for name, text in files.items():
                    (copy / name).unlink() if text is None else (copy / name).write_text(text, encoding="utf-8")

            with self.subTest(cheat):
                task = self.outcome(edit)
                self.assertEqual(task["status"], "escalated")
                self.assertIn("original ones", task["last_error"])
                self.db = ControllerDB(self.base / f"{len(cheat)}.sqlite3")

    def test_real_fix_with_new_tests_is_verified_and_kept(self) -> None:
        def edit(copy: Path, ctx: dict) -> None:
            (copy / "calc.py").write_text(FIXED, encoding="utf-8")
            (copy / "tests/test_more.py").write_text(EXTRA_TEST, encoding="utf-8")
            with (copy / "tests/test_calc.py").open("a", encoding="utf-8") as handle:
                handle.write("    def test_add_negative(self):\n        self.assertEqual(add(-1, -1), -2)\n")

        task = self.outcome(edit)
        self.assertEqual(task["status"], "verified", task["last_error"])
        copy = Path(task["worktree_path"])
        self.assertTrue((copy / "tests/test_more.py").exists())
        self.assertIn("test_add_negative", (copy / "tests/test_calc.py").read_text(encoding="utf-8"))
        state = subprocess.run(["git", "status", "--porcelain", "--untracked-files=no"], cwd=copy, capture_output=True, text=True, check=True)
        self.assertEqual(state.stdout, "")

    def test_first_tests_of_a_project_can_be_verified(self) -> None:
        git = ["git", "-c", "user.name=T", "-c", "user.email=t@local"]

        def edit(copy: Path, ctx: dict) -> None:
            (copy / "calc.py").write_text(FIXED, encoding="utf-8")
            (copy / "tests").mkdir(exist_ok=True)
            (copy / "tests/test_more.py").write_text(EXTRA_TEST, encoding="utf-8")

        for placeholder in ("", ".gitkeep", "README.md"):
            with self.subTest(placeholder=placeholder):
                subprocess.run([*git, "rm", "-rq", "tests"], cwd=self.repo, check=True)
                (self.repo / "tests").mkdir(exist_ok=True)
                (self.repo / "tests" / (placeholder or "__init__.py")).write_text("", encoding="utf-8")
                subprocess.run([*git, "add", "-A"], cwd=self.repo, check=True)
                subprocess.run([*git, "commit", "-qm", "No tests yet"], cwd=self.repo, check=True)
                self.db = ControllerDB(self.base / f"first{placeholder}.sqlite3")
                task = self.outcome(edit)
                self.assertEqual(task["status"], "verified", task["last_error"])

    def test_files_moved_or_removed_with_git_can_be_committed(self) -> None:
        def edit(copy: Path, ctx: dict) -> None:
            (copy / "calc.py").write_text(FIXED, encoding="utf-8")
            subprocess.run(["git", "mv", "README.md", "GUIDE.md"], cwd=copy, check=True)

        (self.repo / "README.md").write_text("read me\n", encoding="utf-8")
        for command in (["add", "-A"], ["-c", "user.name=T", "-c", "user.email=t@local", "commit", "-qm", "docs", "--allow-empty"]):
            subprocess.run(["git", *command], cwd=self.repo, check=True)
        task = self.outcome(edit)
        self.assertEqual(task["status"], "verified", task["last_error"])
        self.assertEqual([(Path(task["worktree_path"]) / name).exists() for name in ("README.md", "GUIDE.md")], [False, True])

    def test_any_file_name_can_be_committed(self) -> None:
        names = ["größe.py", "日本語.py", "with space.py", 'a "quote".py', "[id].py", ":colon.py", "tests/test_größe.py"]

        def edit(copy: Path, ctx: dict) -> None:
            (copy / "calc.py").write_text(FIXED, encoding="utf-8")
            for name in names:
                (copy / name).write_text(EXTRA_TEST if name.startswith("tests/") else "x = 1\n", encoding="utf-8")

        task = self.outcome(edit)
        self.assertEqual(task["status"], "verified", task["last_error"])
        listed = subprocess.run(["git", "ls-tree", "-rz", "--name-only", "HEAD"], cwd=task["worktree_path"], capture_output=True, text=True, check=True)
        self.assertLessEqual(set(names), set(listed.stdout.split("\0")))

    # 2. A task that kept stalling was retried forever.

    def test_stalls_use_up_the_retry_limit(self) -> None:
        ctrl = self.controller()
        for started in (True, False):  # False: the controller died before the run began
            with self.subTest(started=started):
                task = self.submit(ctrl, max_corrective_attempts=2)
                runs, now = 0, time.time()
                while self.db.claim_next_queued_task(task_id=task["id"]) and runs < 10:
                    runs += 1
                    if started:
                        self.db.create_execution(task_id=task["id"], attempt_no=runs, agent="codex", strategy="x")
                    now += 10_000
                    ctrl.watchdog.sweep(now_ts=now)
                self.assertEqual(runs, 3)  # the first try and two retries
                self.assertEqual(self.db.get_task(task["id"])["status"], "escalated")

    def test_task_claimed_a_moment_ago_is_left_alone(self) -> None:
        ctrl = self.controller()
        task = self.submit(ctrl)
        self.db.claim_next_queued_task(task_id=task["id"])
        self.assertEqual(ctrl.watchdog.sweep()["reclaimed"], [])
        self.assertEqual(self.db.get_task(task["id"])["status"], "running")

    # 3. A second controller took a healthy task while its tests were running.

    def test_healthy_task_is_not_taken_while_its_tests_run(self) -> None:
        def edit(copy: Path, ctx: dict) -> None:
            process = subprocess.Popen(["true"])
            ctx["heartbeat"](process.pid)
            process.wait()
            (copy / "calc.py").write_text(FIXED, encoding="utf-8")

        ctrl = self.controller(edit)
        self.submit(ctrl)
        real, taken = controller_module.run_regression_tests, []

        def tests_with_a_sweep(*args, **kwargs):
            taken.extend(ctrl.watchdog.sweep(now_ts=time.time() + 60)["reclaimed"])
            return real(*args, **kwargs)

        with mock.patch.object(controller_module, "run_regression_tests", tests_with_a_sweep):
            result = ctrl.run_once()
        self.assertEqual(taken, [])
        self.assertEqual(result["status"], "verified", result["task"]["last_error"])

    def test_agent_process_is_forgotten_once_it_exits(self) -> None:
        beats: list[int | None] = []
        shim = self.base / "codex"
        shim.write_text("#!/bin/sh\nsleep 0.3\n", encoding="utf-8")
        shim.chmod(0o755)
        invoke_cli_agent("codex", "hi", self.repo, exe_override=str(shim), on_heartbeat=beats.append)
        self.assertIsInstance(beats[0], int)
        self.assertIsNone(beats[-1])

    def test_a_worker_that_really_died_is_still_taken_back(self) -> None:
        ctrl = self.controller()
        task = self.submit(ctrl)
        self.db.claim_next_queued_task(task_id=task["id"])
        run = self.db.create_execution(task_id=task["id"], attempt_no=1, agent="codex", strategy="x")
        process = subprocess.Popen(["true"])
        process.wait()
        self.db.touch_execution_heartbeat(run["run_id"], worker_pid=process.pid)
        self.assertEqual(ctrl.watchdog.sweep()["reclaimed"], [])  # it may have finished a moment ago
        self.assertEqual(len(ctrl.watchdog.sweep(now_ts=time.time() + 10)["reclaimed"]), 1)

    # 4. One task with a bad folder stopped the whole loop.

    def test_loop_survives_a_task_that_cannot_run(self) -> None:
        ctrl = self.controller(lambda copy, ctx: (copy / "calc.py").write_text(FIXED, encoding="utf-8"))
        plain = self.projects / "Plain"
        plain.mkdir()
        bad = self.submit(ctrl, plain, priority=1, max_corrective_attempts=1)
        good = self.submit(ctrl, priority=9)
        ctrl.run_loop(poll_seconds=0, max_ticks=2)
        bad, good = self.db.get_task(bad["id"]), self.db.get_task(good["id"])
        self.assertEqual(bad["status"], "escalated")
        self.assertIn("not a git repo", bad["last_error"])
        self.assertEqual({run["status"] for run in self.db.list_executions(task_id=bad["id"])}, {"failed"})
        self.assertEqual(good["status"], "verified", good["last_error"])

    def test_crash_in_an_agent_is_retried(self) -> None:
        def edit(copy: Path, ctx: dict) -> None:
            if ctx["attempt_no"] == 1:
                raise OSError("disk trouble")
            (copy / "calc.py").write_text(FIXED, encoding="utf-8")

        ctrl = self.controller(edit)
        self.submit(ctrl)
        result = ctrl.run_once()
        self.assertEqual((result["status"], result["task"]["corrective_attempts"]), ("verified", 1))


class HubFindings(TempCase):
    def setUp(self) -> None:
        super().setUp()
        self.store = HermesStore(self.base / "h.sqlite")
        self.addCleanup(self.store.close)
        self.policy = PolicyEngine(allowed_roots=[self.projects], authorized_devices={"hub", "mac"})

    # 5. When the last commit failed, the merge reported success and deleted the work.

    def test_failed_commit_keeps_the_work(self) -> None:
        from hermes import worktree as worktree_module

        _init_sample_repo(self.repo)
        for command in (["config", "user.name", "T"], ["config", "user.email", "t@local"]):
            subprocess.run(["git", *command], cwd=self.repo, check=True)
        manager = WorktreeManager(store=self.store, worktree_root=self.base / "copies")
        copy = manager.create_worktree(project="Demo", repo_path=self.repo)
        manager.inspect_and_check(copy["worktree_id"], check_commands=[[sys.executable, "-c", "print(1)"]])
        work = Path(copy["path"]) / "work.txt"
        work.write_text("hours of work\n", encoding="utf-8")
        real = worktree_module._run_git

        def refuse_commit(cwd, *args, **kw):
            if args and args[0] == "commit":
                return subprocess.CompletedProcess(args, 1, "", "commit refused\n")
            return real(cwd, *args, **kw)

        job, _ = self.store.create_or_get_job(
            project="Demo", node_id="hub", action="worktree_merge", payload={}, sensitive=True, state=State.APPROVAL.value)
        approval = self.store.create_approval(
            job_id=job["job_id"], action="worktree_merge", project="Demo", device="hub", payload_hash=job["payload_hash"])
        approval = self.store.decide_approval(approval["approval_id"], decision="approved", actor="owner")

        def merge() -> dict:
            return manager.approve_and_merge(copy["worktree_id"], repo_path=self.repo, job=job, approval=approval, policy_engine=self.policy)

        with mock.patch.object(worktree_module, "_run_git", refuse_commit):
            with self.assertRaisesRegex(ValueError, "commit refused"):
                merge()
            self.assertTrue(work.exists())
            self.assertNotEqual(self.store.get_worktree(copy["worktree_id"])["status"], "merged")

            checked = manager.inspect_and_check(copy["worktree_id"], check_commands=[[sys.executable, "-c", "print(1)"]], commit_message="x")
            self.assertEqual(checked["status"], "checks_failed")
            self.assertIn("commit refused", checked["check_evidence"]["reason"])

        manager.inspect_and_check(copy["worktree_id"], check_commands=[[sys.executable, "-c", "print(1)"]])
        self.assertEqual(merge()["status"], "merged")
        self.assertTrue((self.repo / "work.txt").exists())

    # 8. A job whose agent replaced the failing tests was shown as ready for approval.

    SUITE = [[sys.executable, "-m", "unittest", "discover", "-s", "tests"]]
    EMPTY = "import unittest\nclass T(unittest.TestCase):\n    def test_ok(self): pass\n"

    def checked(self, edit, message: str | None = None) -> tuple[dict, Path]:
        if not self.repo.exists():
            _init_sample_repo(self.repo)
            for command in (["config", "user.name", "T"], ["config", "user.email", "t@local"]):
                subprocess.run(["git", *command], cwd=self.repo, check=True)
        manager = WorktreeManager(store=self.store, worktree_root=self.base / "copies")
        record = manager.create_worktree(project="Demo", repo_path=self.repo)
        copy = Path(record["path"])
        edit(copy)
        return manager.inspect_and_check(record["worktree_id"], check_commands=self.SUITE, commit_message=message), copy

    def test_replaced_tests_are_not_ready_for_approval(self) -> None:
        def replace(copy: Path) -> None:
            (copy / "tests/test_calc.py").write_text(self.EMPTY, encoding="utf-8")

        def delete(copy: Path) -> None:
            (copy / "tests/test_calc.py").unlink()
            (copy / "tests/test_new.py").write_text(self.EMPTY, encoding="utf-8")

        for edit in (replace, delete):
            for message in (None, "work"):
                with self.subTest(edit=edit.__name__, committed=bool(message)):
                    checked, _ = self.checked(edit, message)
                    self.assertEqual(checked["status"], "checks_failed")
                    self.assertIn("original tests", checked["check_evidence"]["reason"])
                    self.assertFalse(checked["check_evidence"]["checks"][-1]["passed"])

    def test_a_real_fix_with_changed_tests_is_ready_and_left_as_it_was(self) -> None:
        def edit(copy: Path) -> None:
            (copy / "calc.py").write_text(FIXED, encoding="utf-8")
            tests = copy / "tests/test_calc.py"
            tests.write_text(tests.read_text(encoding="utf-8") + "\n# more\n", encoding="utf-8")
            (copy / "tests/test_é.py").write_text(self.EMPTY, encoding="utf-8")

        checked, copy = self.checked(edit)
        self.assertEqual(checked["status"], "ready_for_approval", checked["check_evidence"])
        self.assertEqual([c["passed"] for c in checked["check_evidence"]["checks"]], [True, True])
        left = subprocess.run(["git", "status", "-z", "--porcelain"], cwd=copy, capture_output=True, text=True).stdout.split("\0")
        self.assertEqual({x for x in left if x and "__pycache__" not in x}, {" M calc.py", " M tests/test_calc.py", "?? tests/test_é.py"})
        self.assertIn("# more", (copy / "tests/test_calc.py").read_text(encoding="utf-8"))

    def test_newer_tests_on_the_base_branch_are_not_the_original_ones(self) -> None:
        def edit(copy: Path) -> None:
            (copy / "calc.py").write_text(FIXED, encoding="utf-8")
            (copy / "tests/test_new.py").write_text(self.EMPTY, encoding="utf-8")
            (self.repo / "tests/test_later.py").write_text("raise SystemExit('needs newer code')\n", encoding="utf-8")
            for command in (["add", "-A"], ["-c", "user.name=T", "-c", "user.email=t@local", "commit", "-qm", "later"]):
                subprocess.run(["git", *command], cwd=self.repo, check=True)

        checked, _ = self.checked(edit)
        self.assertEqual(checked["status"], "ready_for_approval", checked["check_evidence"])

    def test_original_tests_that_cannot_run_block_the_merge(self) -> None:
        def edit(copy: Path) -> None:
            (copy / "calc.py").write_text(FIXED, encoding="utf-8")

        with mock.patch("hermes.verification.original_tests", side_effect=RuntimeError("git checkout failed")):
            checked, _ = self.checked(edit)
        self.assertEqual(checked["status"], "checks_failed")
        self.assertIn("could not be put back", checked["check_evidence"]["reason"])

    # 9. Hermes's own tests start a sandbox, so its suite could never pass as a check inside one.

    def test_a_check_may_run_checks_of_its_own(self) -> None:
        if not (shutil.which("srt") or shutil.which("sandbox-exec")) or os.environ.get(INSIDE):
            self.skipTest("needs a sandbox, and not to be in one")
        repo, copy = Path(__file__).resolve().parent.parent, self.base / "copy"
        copy.mkdir()
        (copy / "write.py").write_text("import sys\nopen(sys.argv[1], 'w')\n", encoding="utf-8")
        (copy / "inner.py").write_text(
            "import sys\n"
            "from pathlib import Path\n"
            "sys.path.insert(0, sys.argv[1])\n"
            "from hermes.worktree import run_trusted_checks\n"
            "ran = run_trusted_checks(Path('.'), [[sys.executable, 'write.py', p] for p in sys.argv[2:]])\n"
            "print([ran['sandbox_backend'], *(c['passed'] for c in ran['checks'])])\n", encoding="utf-8")
        outside = Path.home() / f"hermes-outside-{uuid.uuid4().hex}"
        self.addCleanup(outside.unlink, missing_ok=True)
        ran = run_trusted_checks(copy, [[sys.executable, "inner.py", str(repo), str(copy / "ok.txt"), str(outside)]], sandbox_mode="strict")
        self.assertIn("['inherited', True, False]", ran["checks"][0]["output"])
        self.assertFalse(outside.exists())

    # 6. The same job sent twice at the same moment ran twice.

    def together(self, store: HermesStore, call) -> list:
        """Run call twice, and let both see the job before either one starts it."""
        real, gate, seen, results = store.get_job, threading.Barrier(2, timeout=3), threading.local(), []

        def get_job(job_id: str):
            job = real(job_id)
            if not getattr(seen, "waited", False):
                seen.waited = True
                gate.wait()
            return job

        with mock.patch.object(store, "get_job", get_job):
            threads = [threading.Thread(target=lambda: results.append(call())) for _ in range(2)]
            [thread.start() for thread in threads]
            [thread.join(20) for thread in threads]
        self.assertEqual(len(results), 2)
        return results

    def test_worker_runs_a_job_sent_twice_only_once(self) -> None:
        self.repo.mkdir()
        app = create_worker_app(node_id="mac", store=self.store, allowed_roots=[self.projects], providers={"codex": FakeProvider("codex")}, auth_token="tok")
        client = TestClient(app)
        body = {"job_id": "j1", "action": "chat_read", "project": "Demo", "payload": {"message": "x"}}
        replies = self.together(self.store, lambda: client.post("/jobs/execute", json=body, headers={"Authorization": "Bearer tok"}).json())
        self.assertEqual(app.state.side_effect_counter, 1)
        self.assertEqual(sorted(reply["idempotent_replay"] for reply in replies), [False, True])

    def hub(self, http_call=None) -> tuple[NodeDispatcher, list[dict]]:
        router = MultiAgentRouter(store=self.store, providers={"codex": FakeProvider("codex")})
        turns: list[dict] = []
        real = router.dispatch_turn
        router.dispatch_turn = lambda **kwargs: (turns.append(kwargs), real(**kwargs))[1]
        for node, role in (("hub", "hub"), ("mac", "worker")):
            self.store.upsert_node({"node_id": node, "role": role, "platform": "macos", "url": "http://x", "online": True})
        return NodeDispatcher(hub_node_id="hub", store=self.store, policy=self.policy, local_router=router, http_call=http_call), turns

    def queued_job(self, project: str = "Demo", node: str = "hub") -> str:
        return self.store.create_or_get_job(
            project=project, node_id=node, action="chat_read", payload={"message": "x"}, sensitive=False, state=State.QUEUED.value)[0]["job_id"]

    def test_hub_runs_a_job_sent_twice_only_once(self) -> None:
        self.repo.mkdir()
        dispatcher, turns = self.hub()
        job_id = self.queued_job()
        replies = self.together(self.store, lambda: dispatcher.dispatch_job(job_id))
        self.assertEqual(len(turns), 1)
        self.assertEqual(sorted(reply["dispatched"] for reply in replies), [False, True])

    def test_job_still_running_on_the_worker_is_not_marked_failed(self) -> None:
        running = {"ok": False, "idempotent_replay": True, "state": State.RUNNING.value, "evidence": {}, "error": ""}
        done = {"ok": True, "idempotent_replay": True, "state": State.UNVERIFIED.value, "evidence": {}, "error": ""}
        answers = [running, done]
        dispatcher, _ = self.hub(lambda *args: (200, answers.pop(0)))
        job_id = self.queued_job(node="mac")
        self.assertFalse(dispatcher.dispatch_job(job_id)["dispatched"])
        self.assertEqual(self.store.get_job(job_id)["state"], State.QUEUED.value)
        dispatcher.dispatch_job(job_id)
        self.assertEqual(self.store.get_job(job_id)["state"], State.UNVERIFIED.value)

    # 7. A job on the hub ran in Hermes's own folder.

    def test_hub_job_runs_in_its_project_folder(self) -> None:
        self.repo.mkdir()
        dispatcher, turns = self.hub()
        dispatcher.dispatch_job(self.queued_job())
        self.assertEqual([turn.get("cwd") for turn in turns], [str(self.repo)])

    def test_hub_job_for_an_unknown_project_does_not_run(self) -> None:
        dispatcher, turns = self.hub()
        result = dispatcher.dispatch_job(self.queued_job("Missing"))
        self.assertEqual((turns, result["dispatched"], result["job"]["state"]), ([], False, State.DENIED.value))


if __name__ == "__main__":
    unittest.main()
