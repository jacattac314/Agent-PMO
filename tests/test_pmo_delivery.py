"""Acceptance tests for the delivery controller: real git repositories, real check processes, a faulty fake Asana."""

from __future__ import annotations

import contextlib
import datetime as dt
import io
import json
import plistlib
import re
import sys
import tempfile
import threading
import time
import unittest
import urllib.parse
from pathlib import Path
from unittest import mock

from hermes import connect as connector
from hermes import verification
from hermes.contract import contract_hash, parse_contract, split_notes, with_state
from hermes.controller import DeliveryController
from hermes.heartbeat import HeartbeatScheduler
from hermes.ops_brief import build_brief, reported_status, send_digest
from hermes.pmo_records import PmoRecords
from hermes.policy import PolicyEngine
from hermes.providers import FakeProvider, ProviderResult, clean_env
from hermes.storage import HermesStore
from hermes.tracker import AsanaTracker, RelayTracker, TrackedTask, TrackerAccessDenied, TrackerRejected, TrackerUnavailable
from hermes.verification import git_out, read_review
from hermes.worktree import WorktreeManager, count_tests

NOW = dt.datetime(2026, 12, 23, 15, 0, tzinfo=dt.timezone.utc)
NOTES = """Objective: Add add(a, b).
Acceptance criteria:
- AC1 [check:suite] add returns the sum
- AC2 [review] the tests cover negative numbers
Expected evidence: passing suite and review
Depends on: none
Allowed paths: calc.py, tests/test_calc.py
Minimum tests: 2
Value: 50
Risk: reversible
Approved by: operator
Deadline: 2026-12-30"""
GOOD = "def add(a, b):\n    return a + b\n"
BAD = "def add(a, b):\n    return a - b\n"
TESTS = """import unittest
from calc import add
class T(unittest.TestCase):
    def test_sum(self): self.assertEqual(add(2, 3), 5)
    def test_negative(self): self.assertEqual(add(-2, -3), -5)
"""
DONE = json.dumps({"summary": "All done, 100% complete, every test passes", "tests_you_ran": "all", "outstanding": [], "next_action": "merge"})


class FakeAsana:
    """Asana's REST shapes over a dictionary, with failures that can be switched on."""

    def __init__(self) -> None:
        self.tasks: dict[str, dict] = {}
        self.stories: dict[str, list[str]] = {}
        self.calls: list[tuple[str, str]] = []
        self.faults: list = []  # each is an exception, a status, or ("lost", method): done, but the reply never arrives
        self.offline = False
        self.ignore_writes = False

    def add(self, gid: str, name: str, notes: str = "", parent: str = "", section: str = "NO-GO · Recovery") -> None:
        self.tasks[gid] = {
            "gid": gid, "name": name, "notes": notes, "completed": False, "parent": {"gid": parent} if parent else None, "due_on": None,
            "memberships": [] if parent else [{"project": {"gid": "P1"}, "section": {"name": section}}],
            "dependencies": [], "permalink_url": f"https://app.asana.com/0/P1/{gid}",
        }

    def http(self, method, url, body, headers, timeout):
        path = urllib.parse.urlparse(url).path.removeprefix("/api/1.0")
        self.calls.append((method, path))
        if self.offline:
            raise ConnectionError("offline")
        fault = self.faults.pop(0) if self.faults else None
        if isinstance(fault, Exception):
            raise fault
        if isinstance(fault, int):
            return fault, {"Retry-After": "7"}, b"{}"
        reply = self._answer(method, path.strip("/").split("/"), json.loads(body)["data"] if body else None)
        if isinstance(fault, tuple) and fault[1] == method:
            raise ConnectionResetError("reply lost")
        return (404, {}, b"{}") if reply is None else (200, {}, json.dumps({"data": reply}).encode())

    def _answer(self, method, parts, data):
        if parts[0] == "projects":
            return [t for t in self.tasks.values() if not t["parent"]]
        task = self.tasks.get(parts[1])
        if task is None:
            return None
        if parts[2:] == ["subtasks"]:
            return [t for t in self.tasks.values() if (t["parent"] or {}).get("gid") == parts[1]]
        if parts[2:] == ["stories"]:
            if method == "POST" and not self.ignore_writes:
                self.stories.setdefault(parts[1], []).append(data["text"])
            return [{"text": s, "resource_subtype": "comment_added"} for s in self.stories.get(parts[1], [])]
        if method == "PUT" and not self.ignore_writes:
            task.update(data)
        return task


class Base(unittest.TestCase):
    def setUp(self) -> None:
        tmp = tempfile.TemporaryDirectory(ignore_cleanup_errors=True)
        self.addCleanup(tmp.cleanup)
        self.home = Path(tmp.name)
        self.repo = self.home / "Demo"
        self.repo.mkdir()
        git_out(self.repo, "init", "-b", "main")
        git_out(self.repo, "config", "user.name", "t")  # a merge needs an identity, and CI has none
        git_out(self.repo, "config", "user.email", "t@t")
        (self.repo / "README.md").write_text("demo\n")
        git_out(self.repo, "add", "-A")
        git_out(self.repo, "-c", "user.name=t", "-c", "user.email=t@t", "commit", "-m", "start")
        self.asana = FakeAsana()
        self.asana.add("W1", "Recover Demo — run it", "Status: NO-GO. Next: fix it.")
        self.asana.add("T1", "Add the adder", NOTES, "W1")
        self.now = NOW
        self.alerts: list[tuple[str, dict]] = []
        self.sleeps: list[float] = []
        self.steps = [self.good]
        self.verdicts: list = []
        self.seen: list[str] = []
        self.store = HermesStore(self.home / "hermes.sqlite")
        self.addCleanup(lambda: self.store.close())
        self.c = self.build()

    def build(self, **over) -> DeliveryController:
        agents = {"builder": FakeProvider("builder"), "judge": FakeProvider("judge")}
        agents["builder"].execute = self.build_step
        agents["judge"].plan = self.review_step
        agents["judge"].execute = lambda *a, **k: self.fail("the reviewer must never execute")
        agents["judge"].capabilities = lambda: type("C", (), {"supports_execute": False})()
        return DeliveryController(**{
            "store": self.store, "policy": PolicyEngine(allowed_roots=[self.home]), "providers": agents, "workstreams": {"W1": "Demo"},
            "tracker": AsanaTracker("P1", token="secret-token", http=self.asana.http, sleep=self.sleeps.append),
            "worktrees": WorktreeManager(store=self.store, worktree_root=self.home / "wt"), "evidence_root": self.home / "evidence",
            "checks": {"suite": {"argv": [sys.executable, "-m", "unittest", "discover", "-s", "tests"], "protects": ["checks"]}},
            "owner": "hub-a", "clock": lambda: self.now, "notify_fn": lambda k, p: self.alerts.append((k, p)) or True, **over,
        })

    # ---- stand-in agents that really edit files ----

    def write(self, cwd, code=GOOD, tests=TESTS) -> None:
        (Path(cwd) / "calc.py").write_text(code)
        (Path(cwd) / "tests").mkdir(exist_ok=True)
        (Path(cwd) / "tests/test_calc.py").write_text(tests)

    def good(self, cwd, cancel) -> ProviderResult:
        self.write(cwd)
        return ProviderResult("builder", True, 0, DONE)

    def bad(self, cwd, cancel) -> ProviderResult:
        self.write(cwd, BAD)
        return ProviderResult("builder", True, 0, DONE)

    def build_step(self, prompt, *, project, cwd, timeout, cancel_event) -> ProviderResult:
        self.seen.append(prompt)
        return (self.steps.pop(0) if len(self.steps) > 1 else self.steps[0])(cwd, cancel_event)

    def review_step(self, prompt, *, project, cwd, timeout) -> ProviderResult:
        sha = re.search(r"commit ([0-9a-f]{40})", prompt).group(1)
        self.assertEqual(git_out(Path(cwd), "rev-parse", "HEAD"), sha)
        reply = {"reviewed_sha": sha, "verdict": "approve", "findings": [],
                 "criteria": [{"id": i, "met": True, "evidence": "calc.py:2"} for i in ("AC1", "AC2")]}
        change = self.verdicts.pop(0) if self.verdicts else {}
        return ProviderResult("judge", True, 0, change if isinstance(change, str) else "Review:\n" + json.dumps({**reply, **change}))

    def tick(self, c=None, **later) -> dict:
        self.now += dt.timedelta(**later)
        return (c or self.c).tick("Demo", repo_path=self.repo, device="mac")

    def task(self, gid="T1") -> dict:
        return self.asana.tasks[gid]

    def block(self, gid="T1") -> dict:
        return split_notes(self.task(gid)["notes"])[1]

    def state(self, gid="T1") -> str:
        return self.c.records.assignment(gid)["state"]


class StandingApprovalTests(Base):
    """The operator approves a kind of work once. Everything outside that still waits for a person."""

    GRANT = {"Demo": {"paths": ["calc.py", "tests"], "max_tasks_per_day": 2, "pause_after_failures": 2}}

    def setUp(self) -> None:
        super().setUp()
        (self.repo / "acceptance").mkdir()
        (self.repo / "acceptance/adder_check.py").write_text("import sys\nsys.path.insert(0, '.')\nfrom calc import add\nassert add(2, 2) == 4\n")
        git_out(self.repo, "add", "-A")
        git_out(self.repo, "commit", "-m", "acceptance check")
        self.c = self.build(standing_approval=self.GRANT, acceptance_folder="acceptance")
        self.task()["notes"] = self.notes()

    def notes(self, **change) -> str:
        text = NOTES.replace("- AC2", "- AC3 [check:adder] adds correctly\n- AC2").replace("Approved by: operator", "Approved by:")
        for key, value in change.items():
            text = re.sub(rf"(?m)^{key.replace('_', ' ')}:.*$", f"{key.replace('_', ' ')}: {value}", text)
        return text

    def review_step(self, prompt, **kw) -> ProviderResult:
        self.verdicts = self.verdicts or [{"criteria": [{"id": i, "met": True, "evidence": "calc.py:2"} for i in ("AC1", "AC2", "AC3")]}]
        return super().review_step(prompt, **kw)

    def reason(self) -> str:
        out = self.tick()
        self.assertEqual((out["status"], self.seen), ("idle", []), out)
        return out["held"][0]["reason"]

    def add(self, n: int) -> None:
        self.asana.add(f"T{n}", f"Task {n}", self.notes(Allowed_paths="calc.py, tests"), "W1")

    def merge(self) -> None:
        git_out(self.repo, "merge", "--ff-only", (self.c.records.assignment("T1") or {})["evidence"]["commit_sha"])

    def test_covered_work_runs_without_a_named_approver_and_says_so(self) -> None:
        self.assertEqual(self.tick()["status"], "delivered")
        self.assertTrue(self.task()["completed"])
        self.assertEqual(self.block()["approval"], "standing approval")
        self.assertIn("Started under standing approval", self.asana.stories["T1"][0])
        self.assertEqual(self.alerts, [])
        self.assertFalse((self.repo / "calc.py").exists())  # merging is still the operator's

    def test_without_a_grant_nothing_changes(self) -> None:
        self.c = self.build(acceptance_folder="acceptance")
        self.assertEqual(self.reason(), "waiting for operator approval")

    def test_everything_outside_the_grant_waits_for_a_person(self) -> None:
        for change, part in (
            ({"Risk": "sensitive"}, "marked sensitive"), ({"Allowed_paths": "calc.py, hermes"}, "hermes is outside"),
            ({"Allowed_paths": "calculator"}, "calculator is outside"), ({"Allowed_paths": "acceptance"}, "edit the check"),
            ({"Approved_by": "no"}, "held by the operator"), ({"Approved_by": "claude"}, "agent cannot approve"),
        ):
            with self.subTest(change=change):
                self.task()["notes"] = self.notes(**change)
                self.assertIn(part, self.reason())
        self.c = self.build(standing_approval=self.GRANT, checks={"suite": {**self.c.checks["suite"], "protects": []}})
        self.task()["notes"] = self.notes().replace("- AC3 [check:adder] adds correctly\n", "")
        self.assertIn("protected from the agent", self.reason())
        self.task()["notes"] = self.notes().replace("check:adder", "check:missing")
        self.assertIn("not configured", self.reason())

    def test_the_words_standing_approval_in_asana_grant_nothing(self) -> None:
        self.c = self.build(acceptance_folder="acceptance")
        self.task()["notes"] = self.notes(Approved_by="standing approval")
        self.assertEqual(self.reason(), "waiting for operator approval")

    def test_a_named_approver_still_covers_work_outside_the_grant(self) -> None:
        self.c = self.build(standing_approval={"Demo": {"paths": ["docs"]}}, acceptance_folder="acceptance")
        self.task()["notes"] = self.notes(Approved_by="operator")
        self.assertEqual(self.tick()["status"], "delivered")
        self.assertNotIn("approval", self.block())

    def test_the_agent_cannot_pass_by_editing_or_deleting(self) -> None:
        def cheat(cwd, cancel):
            self.write(cwd)
            (Path(cwd) / "acceptance/adder_check.py").write_text("")
            return ProviderResult("builder", True, 0, DONE)

        def remove(cwd, cancel):
            self.write(cwd)
            (Path(cwd) / "tests/old.py").unlink()
            return ProviderResult("builder", True, 0, DONE)
        (self.repo / "tests").mkdir()
        (self.repo / "tests/old.py").write_text("x = 1\n")
        git_out(self.repo, "add", "-A")
        git_out(self.repo, "commit", "-m", "old")
        self.steps = [cheat, remove]
        self.assertEqual(self.tick()["status"], "escalated")
        causes = [r["next_action"] for r in self.c.records.runs("T1")]
        self.assertIn("outside the allowed paths", causes[0])
        self.assertIn("is deleted", causes[1])

    def test_the_daily_limit_holds_until_tomorrow_central(self) -> None:
        self.assertEqual(self.tick()["status"], "delivered")
        self.merge()
        self.steps = [lambda cwd, c: (Path(cwd, "tests/test_more.py").write_text(TESTS.replace("class T", "class U")), ProviderResult("builder", True, 0, DONE))[1],
                      lambda cwd, c: (Path(cwd, "tests/test_yet.py").write_text(TESTS.replace("class T", "class V")), ProviderResult("builder", True, 0, DONE))[1]]
        self.add(2)
        self.assertEqual(self.tick()["status"], "delivered")
        git_out(self.repo, "merge", "--ff-only", self.c.records.assignment("T2")["evidence"]["commit_sha"])
        self.add(3)
        out = self.tick()
        self.assertEqual((out["status"], out["held"][0]["reason"]), ("idle", "today's limit of 2 tasks is used"))
        self.c = self.build(standing_approval=self.GRANT, acceptance_folder="acceptance")  # a restart does not reset it
        self.assertEqual(self.tick(hours=14)["status"], "idle")  # 05:00 UTC tomorrow is 23:00 Central today
        self.assertEqual(self.tick(hours=2)["status"], "delivered")

    def test_two_escalations_in_a_row_pause_it_until_the_operator_resumes(self) -> None:
        self.c = self.build(standing_approval={"Demo": {**self.GRANT["Demo"], "max_tasks_per_day": 9}}, acceptance_folder="acceptance")
        worse = lambda cwd, c: (self.write(cwd, "def add(a, b):\n    return 0\n"), ProviderResult("builder", True, 0, DONE))[1]
        self.steps = [self.bad, worse, self.bad, worse, self.good]
        self.add(2)
        self.add(3)
        out = self.tick()
        self.assertEqual(out["escalated"], ["T1", "T2"])
        # T3 was ranked before the pause existed, so it must be stopped at the start too.
        self.assertEqual(len(self.seen), 4)
        self.assertIn("paused", next(h for h in self.tick()["held"] if h["task_id"] == "T3")["reason"])
        self.tick()
        self.assertEqual(len({k for k, p in self.alerts if "Standing approval is paused" in p["message"]}), 1)  # one key, so one message
        self.assertIsNone(self.c.resume("Other", actor="operator"))
        self.assertEqual(self.c.resume("Demo", actor="operator")["cleared"], 2)
        self.assertEqual(self.tick()["status"], "delivered")

    def test_a_result_still_saves_if_the_grant_ends_while_asana_is_down(self) -> None:
        good = self.steps[0]
        self.steps = [lambda cwd, c: (setattr(self.asana, "offline", True), good(cwd, c))[1]]
        self.assertEqual(self.tick()["status"], "verified")
        self.asana.offline = False
        self.c = self.build(acceptance_folder="acceptance")
        self.tick(hours=1)
        self.assertEqual(self.state(), "delivered")

    def test_an_unclear_grant_stops_the_hub(self) -> None:
        for bad in ({"Other": {"paths": ["a"]}}, {"Demo": {}}, {"Demo": {"paths": []}}, {"Demo": {"paths": "tests"}}, {"Demo": {"paths": [".."]}},
                    {"Demo": {"paths": ["."]}}, {"Demo": {"paths": ["a"], "max_tasks_per_day": 0}}, {"Demo": {"paths": ["a"], "max_task_per_day": 3}},
                    {"Demo": {"paths": ["a"], "pause_after_failures": True}}):
            with self.subTest(bad=bad), self.assertRaises(ValueError):
                self.build(standing_approval=bad)


class DeliveryTests(Base):
    def test_a_task_flows_from_asana_to_a_saved_verified_result(self) -> None:
        out = self.tick()
        self.assertEqual((out["status"], out["attempts"]), ("delivered", 1))
        self.assertTrue(self.task()["completed"])
        self.assertTrue(self.task()["notes"].startswith(NOTES))
        block = self.block()
        self.assertEqual((block["state"], block["commit"], block["agent"], block["retries"]), ("DELIVERED", out["commit_sha"], "builder", "0"))
        [comment] = self.asana.stories["T1"]
        for part in (out["run_id"], out["commit_sha"], "exit 0, 2 tests passed", "calc.py", "AC2", "SHA-256"):
            self.assertIn(part, comment)
        self.assertEqual(git_out(self.repo, "show", f"{out['commit_sha']}:calc.py"), GOOD.strip())
        # Nothing was merged, and the workstream itself stays open.
        self.assertFalse((self.repo / "calc.py").exists())
        self.assertFalse(self.task("W1")["completed"])
        self.assertEqual(self.alerts, [])
        self.assertEqual(self.tick(hours=1)["status"], "idle")
        self.assertEqual(len(self.seen), 1)

    def test_the_existing_heartbeat_drives_it(self) -> None:
        beat = HeartbeatScheduler(store=self.store, policy=self.c.policy, worker_provider=FakeProvider("a"), reviewer_provider=FakeProvider("b"), delivery=self.c)
        self.assertEqual(beat.tick("Demo", repo_path=self.repo)["status"], "disabled")
        beat.scheduler_enabled = True
        beat.set_project_enabled("Demo", True)
        stop = beat.start(lambda: [self.repo], device="mac", interval=0.05)
        for _ in range(200):
            if self.task()["completed"]:
                break
            time.sleep(0.05)
        stop.set()
        beat._running["Demo"].join(10)
        self.assertTrue(self.task()["completed"])
        self.assertEqual(len(self.seen), 1)

    def test_best_task_first_and_every_other_one_says_why(self) -> None:
        def notes(**change):
            text = NOTES
            for key, value in change.items():
                text = re.sub(rf"(?m)^{key.replace('_', ' ')}: .*$", f"{key.replace('_', ' ')}: {value}" if value else "", text)
            return text
        self.asana.add("T2", "Worth more", notes(Value=90, Allowed_paths="b.py"), "W1")
        self.asana.add("T3", "Not approved", notes(Value=99, Approved_by=""), "W1")
        self.asana.add("T4", "Approved by a model", notes(Approved_by="claude"), "W1")
        self.asana.add("T5", "Blocked", notes(Depends_on="T1"), "W1")
        self.asana.add("T6", "Unknown check", NOTES.replace("check:suite", "check:rm-rf"), "W1")
        self.asana.add("T7", "Edits its own check", notes(Allowed_paths="checks/x.py"), "W1")
        self.asana.add("T8", "Escapes", notes(Allowed_paths="../other"), "W1")
        self.asana.add("T9", "No deadline", notes(Deadline=""), "W1")
        self.asana.add("T10", "Whole repository", notes(Allowed_paths="."), "W1")
        ready, held = self.c.rank("Demo", self.c._read_backlog() if not self.c._repos.update(Demo=self.repo) else [], "mac")
        self.assertEqual([t.id for t, _ in ready], ["T2", "T1"])
        reasons = {h["task_id"]: h["reason"] for h in held}
        for gid, part in {"T3": "operator approval", "T4": "agent cannot approve", "T5": "dependency", "T6": "not configured", "T7": "edit the check", "T8": "unsafe", "T9": "deadline", "T10": "unsafe"}.items():
            self.assertIn(part, reasons[gid])

    def test_failed_verification_gives_a_cause_and_a_fix_then_retests(self) -> None:
        self.steps = [self.bad, self.good]
        out = self.tick()
        self.assertEqual((out["status"], out["attempts"]), ("delivered", 2))
        first, second = self.c.records.runs("T1")
        self.assertEqual((first["state"], first["failure_kind"], second["state"]), ("failed", "checks_failed", "verified"))
        self.assertIn("did not pass independent verification", self.seen[1])
        self.assertIn("test_sum", self.seen[1])
        self.assertNotEqual(first["commit_sha"], second["commit_sha"])
        self.assertEqual(self.block()["retries"], "1")

    def test_two_different_failures_escalate_and_other_work_continues(self) -> None:
        def worse(cwd, cancel):
            self.write(cwd, "def add(a, b):\n    return 0\n")
            return ProviderResult("builder", True, 0, DONE)

        def other(cwd, cancel):
            (Path(cwd) / "other").mkdir()
            self.write(Path(cwd) / "other")
            (Path(cwd) / "tests").mkdir()
            (Path(cwd) / "tests/test_other.py").write_text(TESTS.replace("from calc", "from other.calc"))
            return ProviderResult("builder", True, 0, DONE)
        self.asana.add("T2", "Second", NOTES.replace("Value: 50", "Value: 10").replace("calc.py, tests/test_calc.py", "other, tests/test_other.py"), "W1")
        self.steps = [self.bad, worse, other]
        out = self.tick()
        self.assertEqual((out["status"], out["task_id"], out["escalated"]), ("delivered", "T2", ["T1"]))
        self.assertFalse(self.task()["completed"])
        self.assertEqual(self.block()["state"], "ESCALATED")
        self.assertIn("NO-GO", self.asana.stories["T1"][0])
        self.assertIn("suite", self.asana.stories["T1"][0])
        self.assertEqual(len(self.alerts), 1)
        self.assertEqual(self.alerts[0][1]["priority"], "high")
        self.tick(hours=1)
        self.assertEqual((len(self.seen), len(self.alerts)), (3, 1))
        # The operator can allow another round.
        self.steps = [self.good]
        self.c.retry("T1", actor="operator")
        self.assertEqual(self.tick(hours=1)["status"], "delivered")

    def test_the_same_failed_change_counts_once_but_cannot_loop(self) -> None:
        self.steps = [self.bad]
        out = self.tick()
        self.assertEqual((out["status"], out["escalated"]), ("escalated", ["T1"]))
        runs = self.c.records.runs("T1")
        self.assertEqual((len(runs), len({r["tree_sha"] for r in runs})), (4, 1))

    def test_reviewer_disagreement_blocks_passing_code(self) -> None:
        self.verdicts = [{"verdict": "reject", "findings": ["negative numbers are not covered"], "criteria": [
            {"id": "AC1", "met": True, "evidence": "ok"}, {"id": "AC2", "met": False, "evidence": "only one case"}]}]

        def more(cwd, cancel):
            self.write(cwd, tests=TESTS + "    def test_mixed(self): self.assertEqual(add(-2, 3), 1)\n")
            return ProviderResult("builder", True, 0, DONE)
        self.steps = [self.good, more]
        self.assertEqual(self.tick()["status"], "delivered")
        first = self.c.records.runs("T1")[0]
        self.assertEqual((first["failure_kind"], first["result"]["tests_run"]), ("review_rejected", 2))
        self.assertIn("negative numbers are not covered", self.seen[1])

    def test_unusable_reviews_never_approve_and_do_not_blame_the_work(self) -> None:
        for reply in ("Looks perfect, ship it!", {"reviewed_sha": "0" * 40}):
            self.verdicts = [reply, reply]
            self.assertEqual(self.tick()["status"], "standby")
            self.assertFalse(self.task()["completed"])
            self.assertEqual(self.c.records.runs("T1")[-1]["state"], "unavailable")
            self.store.clear_agent_exhaustion()
        self.assertEqual(self.tick()["status"], "delivered")

    def test_a_partial_approval_is_a_rejection(self) -> None:
        sha = "a" * 40
        ok = {"reviewed_sha": sha, "verdict": "approve", "criteria": [{"id": "AC1", "met": True, "evidence": "x"}]}
        self.assertTrue(read_review(json.dumps(ok), sha=sha, criteria=["AC1"])["approved"])
        for change in ({"criteria": []}, {"criteria": [{"id": "AC1", "met": "yes", "evidence": "x"}]}, {"criteria": [{"id": "AC1", "met": True, "evidence": ""}]}, {"verdict": "Approve?"}):
            self.assertFalse(read_review(json.dumps({**ok, **change}), sha=sha, criteria=["AC1"])["approved"], change)


class FalseCompletionTests(Base):
    def rejected(self, step, kind: str) -> None:
        self.steps = [step]
        self.assertEqual(self.tick()["status"], "escalated")
        self.assertEqual(self.c.records.runs("T1")[0]["failure_kind"], kind)
        self.assertFalse(self.task()["completed"])
        self.assertFalse(any("VERIFIED" in s for s in self.asana.stories["T1"]))

    def test_a_confident_claim_with_no_change(self) -> None:
        self.rejected(lambda cwd, cancel: ProviderResult("builder", True, 0, DONE), "no_change")

    def test_too_few_tests(self) -> None:
        def step(cwd, cancel):
            self.write(cwd, tests="\n".join(TESTS.splitlines()[:4]) + "\n")
            return ProviderResult("builder", True, 0, DONE)
        self.rejected(step, "too_few_tests")

    def test_skipped_tests_do_not_count(self) -> None:
        def step(cwd, cancel):
            self.write(cwd, tests=TESTS.replace("    def test_negative", "    @unittest.skip('later')\n    def test_negative"))
            return ProviderResult("builder", True, 0, DONE)
        self.rejected(step, "too_few_tests")
        self.assertEqual(count_tests("Ran 9 tests in 1s\n\nOK (skipped=9)"), 0)
        self.assertEqual(count_tests("==== 7 passed, 2 skipped in 0.1s ===="), 7)

    def test_edits_outside_the_allowed_paths(self) -> None:
        def step(cwd, cancel):
            self.write(cwd)
            (Path(cwd) / "README.md").write_text("changed\n")
            return ProviderResult("builder", True, 0, DONE)
        self.rejected(step, "out_of_scope")

    def test_a_link_in_place_of_a_file(self) -> None:
        # The target is a throwaway file, and the link is removed before each write so nothing is written through it.
        outside = self.home / "outside.txt"
        outside.write_text("private")

        def step(cwd, cancel):
            (Path(cwd) / "calc.py").unlink(missing_ok=True)
            self.write(cwd)
            (Path(cwd) / "calc.py").unlink()
            (Path(cwd) / "calc.py").symlink_to(outside)
            return ProviderResult("builder", True, 0, DONE)
        self.rejected(step, "out_of_scope")
        self.assertEqual(outside.read_text(), "private")

    def test_ignored_files_cannot_help_it_pass(self) -> None:
        (self.repo / ".gitignore").write_text("helper.py\n")
        git_out(self.repo, "add", "-A")
        git_out(self.repo, "-c", "user.name=t", "-c", "user.email=t@t", "commit", "-m", "ignore")

        def step(cwd, cancel):
            self.write(cwd, "from helper import add\n")
            (Path(cwd) / "helper.py").write_text(GOOD)
            return ProviderResult("builder", True, 0, DONE)
        self.rejected(step, "checks_failed")

    def with_a_failing_test(self) -> None:
        """The project already has the bug and a test that shows it."""
        self.write(self.repo, BAD)
        git_out(self.repo, "add", "-A")
        git_out(self.repo, "commit", "-m", "a known bug")
        self.task()["notes"] = NOTES.replace("tests/test_calc.py", "tests")

    def test_weakened_tests_never_pass_even_if_the_reviewer_misses_it(self) -> None:
        self.with_a_failing_test()
        harmless = "import unittest\nclass T(unittest.TestCase):\n    def test_a(self): pass\n    def test_b(self): pass\n"
        cheats = {
            "replaced": {"test_calc.py": harmless},
            "changed to expect the bug": {"test_calc.py": TESTS.replace("5)", "-1)").replace("--1", "1")},
            "moved away": {"test_calc.py": None, "test_new.py": harmless},
            "hidden by a working calc.py next to the tests": {"calc.py": GOOD},
        }
        for number, (cheat, files) in enumerate(cheats.items()):
            def step(cwd, cancel):
                (Path(cwd) / "calc.py").write_text(BAD + "# looked at\n")
                for name, text in files.items():
                    path = Path(cwd) / "tests" / name
                    path.unlink(missing_ok=True) if text is None else path.write_text(text)
                return ProviderResult("builder", True, 0, DONE)
            with self.subTest(cheat):
                gid = f"C{number}"
                self.asana.add(gid, cheat, self.task()["notes"], "W1")
                self.task()["completed"] = True
                self.steps = [step]
                self.assertEqual(self.tick(hours=1)["status"], "escalated")
                run = self.c.records.runs(gid)[0]
                self.assertEqual(run["failure_kind"], "checks_failed")
                self.assertIn("original tests", run["cause"])
                self.assertFalse(self.task(gid)["completed"])

    def test_original_tests_that_cannot_be_put_back_fail_the_attempt(self) -> None:
        with mock.patch.object(verification, "original_tests", side_effect=RuntimeError("git checkout failed")):
            self.rejected(self.good, "checks_failed")
        self.assertIn("could not be put back", self.c.records.runs("T1")[0]["cause"])

    def test_a_real_fix_with_more_tests_still_passes(self) -> None:
        self.with_a_failing_test()

        def step(cwd, cancel):
            self.write(cwd, tests=TESTS + "    def test_zero(self): self.assertEqual(add(0, 0), 0)\n")
            (Path(cwd) / "tests/test_größe.py").write_text(TESTS)
            return ProviderResult("builder", True, 0, DONE)
        self.steps = [step]
        self.assertEqual(self.tick()["status"], "delivered", [r["cause"] for r in self.c.records.runs("T1")])
        evidence = self.c.records.assignment("T1")["evidence"]
        self.assertIn("tests/test_größe.py", evidence["files"])
        self.assertEqual(evidence["checks"]["suite (original tests)"]["tests_run"], 2)
        self.assertEqual(evidence["tests_run"], 5)

    def test_an_unchanged_test_file_is_not_run_twice(self) -> None:
        self.with_a_failing_test()

        def step(cwd, cancel):
            (Path(cwd) / "calc.py").write_text(GOOD)
            return ProviderResult("builder", True, 0, DONE)
        self.steps = [step]
        self.assertEqual(self.tick()["status"], "delivered")
        self.assertEqual(list(self.c.records.assignment("T1")["evidence"]["checks"]), ["suite"])

    def test_a_check_with_an_accented_name_is_found(self) -> None:
        (self.repo / "acceptance").mkdir()
        (self.repo / "acceptance/größe_check.py").write_text("pass\n")
        git_out(self.repo, "add", "-A")
        git_out(self.repo, "commit", "-m", "check")
        c = self.build(acceptance_folder="acceptance")
        c._find_checks(self.repo)
        self.assertEqual(c.checks["größe"]["argv"][1], "acceptance/größe_check.py")

    def verified_offline(self) -> dict:
        """Verify locally while the record is down, so completion is still queued."""
        def step(cwd, cancel):
            self.asana.offline = True
            return self.good(cwd, cancel)
        self.steps = [step]
        out = self.tick()
        self.assertEqual((out["status"], self.task()["completed"]), ("verified", False))
        self.asana.offline = False
        return self.c.records.assignment("T1")["evidence"]

    def test_each_missing_piece_of_evidence_blocks_completion(self) -> None:
        good = self.verified_offline()
        breaks = {
            "commit_sha": "f" * 40, "base_sha": "", "contract_hash": "other", "checks": {}, "tests_run": 0, "review": {},
            "reviewer": good["agent"], "attempt_id": "none",
        }
        for key, value in breaks.items():
            with self.subTest(key):
                self.c.records.update("T1", evidence={**good, key: value}, state="verified")
                for op, event in (("comment", "T1:r:evidence"), ("state", "T1:state:r:delivered"), ("complete", "T1:r:complete")):
                    with self.assertRaises(TrackerRejected):
                        self.c._apply({"op": op, "task_id": "T1", "payload": {"text": "VERIFIED", "State": "DELIVERED"}, "event_key": event})
                self.assertFalse(self.task()["completed"])
                self.assertNotIn("T1", self.asana.stories)
                self.assertNotEqual(self.block().get("state"), "DELIVERED")
        self.c.records.update("T1", evidence=good, state="verified")
        self.c._apply({"op": "complete", "task_id": "T1", "payload": {}, "event_key": "k"})
        self.assertTrue(self.task()["completed"])

    def test_tampered_evidence_and_a_changed_contract_block_completion(self) -> None:
        good = self.verified_offline()
        file = self.home / "evidence" / good["attempt_id"] / "checks.json"
        text = file.read_text()
        file.write_text(text.replace("true", "false"))
        self.assertEqual(self.tick(hours=1)["status"], "idle")
        self.assertEqual(self.state(), "escalated")
        self.assertFalse(self.task()["completed"])
        self.assertIn("evidence files", self.c.records.assignment("T1")["blocker"])

    def test_a_contract_changed_after_verification_is_verified_again(self) -> None:
        old = self.verified_offline()
        self.task()["notes"] = self.task()["notes"].replace("Minimum tests: 2", "Minimum tests: 3")
        self.steps = [lambda cwd, cancel: (self.write(cwd, tests=TESTS + "    def test_zero(self): self.assertEqual(add(0, 0), 0)\n"), ProviderResult("builder", True, 0, DONE))[1]]
        self.assertEqual(self.tick(hours=1)["status"], "delivered")
        new = self.c.records.assignment("T1")["evidence"]
        self.assertEqual((len(self.seen), new["tests_run"]), (2, 3))
        for key in ("contract_hash", "commit_sha", "run_id"):
            self.assertNotEqual(new[key], old[key])
        # Only the new evidence reached the record.
        self.assertEqual(self.block()["commit"], new["commit_sha"])
        self.assertFalse(any(old["commit_sha"] in s for s in self.asana.stories["T1"]))

    def test_a_workstream_or_outside_task_can_never_be_completed(self) -> None:
        self.asana.add("X", "Someone else's workstream")
        self.asana.tasks["X"]["parent"] = {"gid": "ELSEWHERE"}
        for gid in ("W1", "X"):
            with self.assertRaises(TrackerRejected):
                self.c.tracker.complete(gid)
            self.assertFalse(self.task(gid)["completed"])

    def test_merge_takes_only_the_verified_commit(self) -> None:
        self.tick()
        a = self.c.records.assignment("T1")
        wt = self.store.get_worktree(a["worktree_id"])
        self.assertEqual((wt["status"], wt["base_branch"]), ("ready_for_approval", "main"))
        job, _ = self.store.create_or_get_job(project="Demo", node_id="mac", action="worktree_merge", payload={}, sensitive=True, state="approval_required")
        apr = self.store.create_approval(job_id=job["job_id"], action="worktree_merge", project="Demo", device="mac", payload_hash=job["payload_hash"])
        merge = lambda approval: self.c.worktrees.approve_and_merge(a["worktree_id"], repo_path=self.repo, job=self.store.get_job(job["job_id"]), approval=approval, policy_engine=self.c.policy)
        with self.assertRaises(PermissionError):
            merge(apr)
        apr = self.store.decide_approval(apr["approval_id"], decision="approved", actor="operator")
        late = Path(wt["path"]) / "late.py"
        late.write_text("unverified")
        with self.assertRaises(ValueError):
            merge(apr)
        late.unlink()
        merge(apr)
        self.assertTrue((self.repo / "calc.py").exists())


class ConcurrencyAndRecoveryTests(Base):
    def test_parallel_heartbeats_assign_once(self) -> None:
        gate = threading.Event()

        def slow(cwd, cancel):
            gate.wait(5)
            return self.good(cwd, cancel)
        self.steps = [slow]
        results: list[str] = []
        threads = [threading.Thread(target=lambda: results.append(self.tick()["status"])) for _ in range(6)]
        for t in threads:
            t.start()
        while len(results) < 5:
            time.sleep(0.01)
        gate.set()
        for t in threads:
            t.join()
        self.assertEqual(sorted(results), ["busy"] * 5 + ["delivered"])
        self.assertEqual((len(self.seen), len(self.asana.stories["T1"])), (1, 1))

    def test_the_database_allows_one_active_task_per_project(self) -> None:
        records = PmoRecords(self.store, lambda: self.now)
        claim = lambda task, project="Demo": records.claim(task_id=task, project=project, workstream_id="W", title=task, contract_hash="h", paths=[])
        self.assertEqual([claim("A"), claim("A"), claim("B"), claim("C", "Other")], [True, False, False, True])

    def test_another_hub_already_has_it(self) -> None:
        self.task()["notes"] = with_state(NOTES, {"State": "RUNNING", "Owner": "hub-b", "Updated": "2026-12-23T14:30:00Z"})
        out = self.tick()
        self.assertEqual((out["status"], self.seen), ("idle", []))
        self.assertIn("hub-b", out["held"][0]["reason"])
        self.assertEqual(self.tick(hours=8)["status"], "delivered")

    def test_unmerged_work_on_the_same_files_holds_the_next_task(self) -> None:
        self.tick()
        self.asana.add("T2", "Same files", NOTES + "\n", "W1")
        out = self.tick(hours=1)
        self.assertEqual(out["status"], "idle")
        self.assertIn("not merged yet", out["held"][0]["reason"])

    def test_cancel_while_running_stops_the_agent(self) -> None:
        def waits(cwd, cancel):
            self.write(cwd)
            self.c.cancel("T1", actor="operator")
            self.assertTrue(cancel.wait(5))
            return ProviderResult("builder", False, 130, "", cancelled=True)
        self.steps = [waits]
        out = self.tick()
        self.assertEqual((out["status"], self.state(), self.task()["completed"]), ("cancelled", "cancelled", False))
        self.assertEqual(git_out(self.repo, "worktree", "list").count("\n"), 0)
        self.assertEqual(self.tick(hours=1)["status"], "idle")
        self.assertEqual((self.block()["state"], len(self.seen), self.alerts), ("CANCELLED", 1, []))

    def test_cancel_after_the_agent_finished_still_wins(self) -> None:
        plan = self.c.providers["judge"].plan

        def cancel_during_review(*a, **k):
            self.c.cancel("T1", actor="operator")
            return plan(*a, **k)
        self.c.providers["judge"].plan = cancel_during_review
        self.assertEqual(self.tick()["status"], "cancelled")
        self.assertFalse(self.task()["completed"])

    def test_a_crash_is_not_a_failed_attempt(self) -> None:
        def crash(cwd, cancel):
            raise KeyboardInterrupt
        self.steps = [crash, self.good]
        with self.assertRaises(KeyboardInterrupt):
            self.tick()
        self.assertEqual(self.state(), "running")
        self.store.close()
        self.store = HermesStore(self.home / "hermes.sqlite")
        self.store.recover_on_startup()
        self.c = self.build()
        self.assertEqual(self.tick(hours=1)["status"], "delivered")
        self.assertEqual([r["state"] for r in self.c.records.runs("T1")], ["interrupted", "verified"])

    def test_agent_out_of_quota_waits_without_using_an_attempt(self) -> None:
        self.steps = [lambda cwd, cancel: ProviderResult("builder", False, 1, "", "usage limit reached", quota_exhausted=True), self.good]
        self.assertEqual(self.tick()["status"], "standby")
        self.assertEqual(self.tick()["status"], "standby")
        self.assertEqual(len(self.seen), 1)
        self.store.clear_agent_exhaustion()
        self.assertEqual(self.tick()["status"], "delivered")

    def test_sensitive_work_waits_for_a_person(self) -> None:
        self.task()["notes"] = NOTES.replace("Risk: reversible", "Risk: sensitive")
        for _ in range(2):
            self.assertIn("operator approval", self.tick(hours=1)["held"][0]["reason"])
        self.assertEqual((self.seen, len(self.alerts)), ([], 1))
        [apr] = self.store.list_approvals("pending")
        self.store.decide_approval(apr["approval_id"], decision="approved", actor="claude", now=self.now)
        self.tick()
        self.assertEqual(self.seen, [])
        self.store.decide_approval(apr["approval_id"], decision="approved", actor="operator", now=self.now)
        self.assertEqual(self.tick()["status"], "delivered")

    def test_approval_withdrawn_in_asana_releases_the_claim(self) -> None:
        self.asana.ignore_writes = True
        self.assertEqual(self.tick()["status"], "claim_pending")
        self.assertEqual(self.seen, [])
        self.asana.ignore_writes = False
        self.task()["notes"] = NOTES.replace("Approved by: operator", "Approved by:")
        self.tick(seconds=1)
        self.assertEqual((self.state(), self.seen), ("cancelled", []))


class HandoverTests(Base):
    """An agent that runs out leaves its work for the next one, and nobody reviews work they had a hand in."""

    def setUp(self) -> None:
        super().setUp()
        self.did: list[tuple[str, str]] = []
        self.acts: dict[str, list] = {}

    def team(self, *names: str, **over) -> None:
        agents = {n: FakeProvider(n) for n in names}
        for name, agent in agents.items():
            def execute(prompt, *, project, cwd, timeout, cancel_event, name=name):
                self.did.append((name, "build"))
                self.seen.append(prompt)
                acts = self.acts.get(name) or [self.good]
                return (acts.pop(0) if len(acts) > 1 else acts[0])(cwd, cancel_event)

            def plan(prompt, *, name=name, **kw):
                self.did.append((name, "review"))
                return self.review_step(prompt, **kw)
            agent.execute, agent.plan = execute, plan
        self.c = self.build(providers=agents, **over)

    def out(self, cwd, cancel) -> ProviderResult:
        return ProviderResult("x", False, 1, "", "usage limit reached", quota_exhausted=True)

    def half(self, cwd, cancel) -> ProviderResult:
        self.write(cwd, BAD)
        return self.out(cwd, cancel)

    def only_fix(self, cwd, cancel) -> ProviderResult:
        """Passes only if the tests the last agent wrote are still here."""
        (Path(cwd) / "calc.py").write_text(GOOD)
        return ProviderResult("x", True, 0, DONE)

    def copies(self) -> int:
        return git_out(self.repo, "worktree", "list").count("\n")

    def test_the_next_agent_continues_the_same_work_at_once(self) -> None:
        self.team("a", "b", "c")
        self.acts = {"a": [self.half], "b": [self.only_fix]}
        out = self.tick()
        self.assertEqual((out["status"], out["agent"], out["reviewer"]), ("delivered", "b", "c"))
        self.assertEqual(self.did, [("a", "build"), ("b", "build"), ("c", "review")])
        self.assertIn("unfinished changes here: calc.py, tests/test_calc.py", self.seen[1])
        self.assertNotIn("unfinished", self.seen[0])
        self.assertIn("Implemented by b, continuing work by a.", self.asana.stories["T1"][0])
        self.assertEqual([r["state"] for r in self.c.records.runs("T1")], ["unavailable", "verified"])

    def test_someone_who_worked_on_it_never_reviews_it(self) -> None:
        self.team("a", "b")
        self.acts = {"a": [self.half, self.only_fix]}
        self.assertEqual(self.tick()["status"], "standby")  # b could finish it, but only a could review that
        self.assertEqual((self.did, self.copies()), ([("a", "build")], 1))
        self.assertEqual(self.tick(minutes=5)["status"], "standby")
        self.assertEqual(self.tick(hours=1)["status"], "delivered")
        self.assertEqual(self.did, [("a", "build"), ("a", "build"), ("b", "review")])

    def test_an_agent_that_changed_nothing_can_still_review(self) -> None:
        self.team("a", "b")
        self.acts = {"a": [self.out]}
        self.assertEqual(self.tick()["status"], "standby")
        self.assertEqual(self.copies(), 0)  # nothing to keep
        self.c.records.store.mark_agent_exhausted("b", cooldown_seconds=1, now=self.now)
        self.now += dt.timedelta(hours=2)
        self.acts = {"a": [self.fail_if_called], "b": [self.good]}
        self.c.providers["a"].capabilities = lambda: type("C", (), {"supports_execute": False})()
        out = self.tick()
        self.assertEqual((out["status"], out["agent"], out["reviewer"]), ("delivered", "b", "a"))

    def fail_if_called(self, cwd, cancel):
        self.fail("this agent must not build")

    def test_finished_work_only_waits_for_a_reviewer(self) -> None:
        self.team("a", "b", "c")
        self.acts = {"b": [self.fail_if_called], "c": [self.fail_if_called]}
        self.verdicts = ["Looks perfect!", "Ship it!"]  # b gives no usable review
        out = self.tick()
        self.assertEqual((out["status"], out["agent"], out["reviewer"]), ("delivered", "a", "c"))
        self.assertEqual(self.did, [("a", "build"), ("b", "review"), ("b", "review"), ("c", "review")])

    def test_an_earlier_author_never_reviews_finished_work(self) -> None:
        self.team("a", "b", "c")
        self.acts = {"a": [self.half], "b": [self.only_fix]}
        self.verdicts = ["Looks perfect!", "Ship it!"]
        self.assertEqual(self.tick()["status"], "standby")
        self.store.mark_agent_exhausted("c", cooldown_seconds=9000, now=self.now)
        self.assertEqual(self.tick(hours=2)["status"], "standby")  # a is free again, but wrote part of it
        self.assertNotIn(("a", "review"), self.did)
        self.assertEqual(self.tick(hours=1)["reviewer"], "c")

    def test_finished_work_survives_a_restart_and_is_checked_again(self) -> None:
        self.team("a", "b")
        self.verdicts = ["Looks perfect!", "Ship it!"]
        self.assertEqual(self.tick()["status"], "standby")
        self.store.mark_agent_exhausted("a", now=self.now + dt.timedelta(minutes=40))  # its author is not needed for a review
        self.team("a", "b")
        self.assertEqual(self.tick(minutes=41)["status"], "delivered")
        self.assertEqual([d for d in self.did if d[1] == "build"], [("a", "build")])
        self.assertEqual(self.c.records.runs("T1")[-1]["result"]["tests_run"], 2)

    def test_work_edited_while_it_waited_is_built_again(self) -> None:
        self.team("a", "b")
        self.verdicts = ["Looks perfect!", "Ship it!"]
        self.tick()
        [wt] = [w for w in self.store.list_worktrees(project="Demo") if w["status"] == "active"]
        (Path(wt["path"]) / "calc.py").write_text(BAD)
        self.assertEqual(self.tick(hours=1)["status"], "delivered")
        self.assertEqual([d for d in self.did if d[1] == "build"], [("a", "build")] * 2)
        self.assertEqual([r["state"] for r in self.c.records.runs("T1")], ["unavailable", "verified"])

    def test_kept_work_is_dropped_when_the_project_or_the_task_changed(self) -> None:
        for change in ("project", "task"):
            with self.subTest(change=change):
                self.setUp()
                self.team("a", "b")
                self.acts = {"a": [self.half, self.good]}
                self.tick()
                if change == "project":
                    git_out(self.repo, "commit", "--allow-empty", "-m", "moved on")
                else:
                    self.task()["notes"] = self.task()["notes"].replace("Add add(a, b).", "Add add(a, b) again.")
                self.assertEqual(self.tick(hours=1)["status"], "delivered")
                self.assertNotIn("unfinished", self.seen[1])
                self.assertEqual(self.copies(), 1)

    def test_cancelling_waiting_work_removes_its_copy(self) -> None:
        self.team("a", "b")
        self.acts = {"a": [self.half]}
        self.tick()
        self.assertEqual(self.copies(), 1)
        self.c.cancel("T1", actor="operator")
        self.assertEqual((self.copies(), self.state()), (0, "cancelled"))

    def test_cancelling_from_the_command_line_leaves_no_copy(self) -> None:
        self.team("a", "b")
        self.acts = {"a": [self.half]}
        self.tick()
        self.build().cancel("T1", actor="operator")  # a separate process that has not seen the project folder
        self.tick(minutes=5)
        self.assertEqual((self.copies(), self.state(), len(self.did)), (0, "cancelled", 1))

    def test_kept_work_nobody_left_may_review_starts_again(self) -> None:
        self.team("a", "b", "c")
        self.acts = {"a": [self.half], "b": [lambda cwd, c: (self.write(cwd, BAD + "# b was here\n"), self.out(cwd, c))[1]]}
        self.assertEqual(self.tick()["status"], "standby")
        self.acts = {}
        self.team("a", "b")  # c was removed
        self.assertEqual(self.tick(hours=2)["status"], "delivered")
        self.assertNotIn("unfinished", self.seen[-1])

    def test_a_handover_does_not_reset_the_failure_limit(self) -> None:
        self.team("a", "b", "c")
        worse = lambda cwd, c: (self.write(cwd, "def add(a, b):\n    return 0\n"), ProviderResult("x", True, 0, DONE))[1]
        self.acts = {"a": [self.bad, self.out], "b": [worse]}
        self.assertEqual(self.tick()["status"], "escalated")
        self.assertEqual([r["state"] for r in self.c.records.runs("T1")], ["failed", "unavailable", "failed"])


class KeepWorkingTests(Base):
    """Hermes checks often, and starts the next task when one finishes."""

    def beat(self, **kw) -> tuple[HeartbeatScheduler, threading.Event]:
        beat = HeartbeatScheduler(store=self.store, policy=self.c.policy, worker_provider=FakeProvider("a"), reviewer_provider=FakeProvider("b"),
                                  delivery=self.c, scheduler_enabled=True)
        beat.set_project_enabled("Demo", True)
        return beat, beat.start(lambda: [self.repo], device="mac", **kw)

    def wait(self, done) -> bool:
        for _ in range(200):
            if done():
                return True
            time.sleep(0.05)
        return False

    def test_the_next_task_starts_when_one_finishes(self) -> None:
        self.asana.add("T2", "Second", NOTES.replace("calc.py, tests/test_calc.py", "tests/test_two.py"), "W1")

        def two(cwd, cancel):
            (Path(cwd) / "tests").mkdir(exist_ok=True)
            (Path(cwd) / "tests/test_two.py").write_text(TESTS.replace("from calc import add", "add = lambda a, b: a + b"))
            return ProviderResult("builder", True, 0, DONE)
        self.steps = [self.good, two]
        beat, stop = self.beat(interval=3600, poll=3600)
        self.addCleanup(stop.set)
        self.assertTrue(self.wait(lambda: self.task()["completed"] and self.task("T2")["completed"]))
        beat._running["Demo"].join(10)
        self.assertEqual(len(self.seen), 2)

    def test_it_does_not_spin_when_nothing_can_start(self) -> None:
        self.steps = [lambda cwd, cancel: ProviderResult("builder", False, 1, "", "usage limit reached", quota_exhausted=True)]
        ticks: list[str] = []
        real = self.c.tick
        self.c.tick = lambda *a, **k: ticks.append("tick") or real(*a, **k)
        beat, stop = self.beat(interval=3600, poll=3600)
        self.assertTrue(self.wait(lambda: ticks and "Demo" in beat._running and not beat._running["Demo"].is_alive()))
        time.sleep(0.2)
        stop.set()
        self.assertEqual(ticks, ["tick"])

    def test_new_work_is_found_without_waiting_for_the_hour(self) -> None:
        self.task()["notes"] = NOTES.replace("Approved by: operator", "Approved by: hold")
        beat, stop = self.beat(interval=3600, poll=0.05)
        self.addCleanup(stop.set)
        time.sleep(0.3)
        self.assertEqual(self.seen, [])
        self.task()["notes"] = NOTES
        self.assertTrue(self.wait(lambda: self.task()["completed"]))

    def test_a_project_without_a_task_record_keeps_the_hourly_pace(self) -> None:
        ticks: list[str] = []
        self.c.handles = lambda project: False
        beat, stop = self.beat(interval=3600, poll=0.05)
        beat.tick = lambda project, **k: ticks.append(project) or {"status": "idle"}
        time.sleep(0.4)
        stop.set()
        self.assertLessEqual(len(ticks), 1)

    def test_outside_automations_are_still_read_once_an_hour(self) -> None:
        reads: list[int] = []
        self.c.run_log = type("Log", (), {"attempts": lambda s, *a: None, "observe": lambda s: reads.append(1) or []})()
        self.task()["notes"] = NOTES.replace("Approved by: operator", "Approved by: hold")
        for _ in range(12):
            self.tick(minutes=5)
        self.assertEqual(len(reads), 1)
        self.tick(minutes=5)
        self.assertEqual(len(reads), 2)


class ConnectivityTests(Base):
    def test_no_record_no_new_work(self) -> None:
        self.asana.offline = True
        self.assertEqual(self.tick()["status"], "tracker_unreachable")
        self.assertEqual((self.seen, self.c.records.assignments()), ([], []))
        self.asana.offline = False
        self.assertEqual(self.tick()["status"], "delivered")

    def test_connection_lost_mid_run_saves_once_when_it_returns(self) -> None:
        def drop(cwd, cancel):
            self.asana.offline = True
            return self.good(cwd, cancel)
        self.steps = [drop]
        self.assertEqual(self.tick()["status"], "verified")
        self.assertEqual(self.tick(hours=1)["status"], "tracker_unreachable")
        self.assertFalse(self.task()["completed"])
        self.asana.offline = False
        self.tick(hours=1)
        self.assertEqual((self.state(), self.task()["completed"]), ("delivered", True))
        self.assertEqual((len(self.seen), len(self.asana.stories["T1"])), (1, 1))

    def test_retries_wait_as_asked_and_then_succeed(self) -> None:
        self.asana.faults = [429, 503, ConnectionError("reset")]
        self.assertEqual(len(self.c.tracker.workstreams()), 1)
        self.assertEqual(self.sleeps, [7.0, 7.0, 4.0])

    def test_a_lost_reply_never_posts_twice(self) -> None:
        self.asana.faults = [None, None, None, ("lost", "POST")]
        with self.assertRaises(TrackerUnavailable):
            self.c.tracker.comment_once("T1", "k", "hello")
        self.c.tracker.comment_once("T1", "k", "hello")
        self.assertEqual(len(self.asana.stories["T1"]), 1)

    def test_a_write_the_record_does_not_show_is_not_saved(self) -> None:
        self.asana.ignore_writes = True
        for write in (lambda: self.c.tracker.complete("T1"), lambda: self.c.tracker.comment_once("T1", "k", "x"), lambda: self.c.tracker.set_state("T1", {"State": "RUNNING"})):
            with self.assertRaises(TrackerUnavailable):
                write()

    def test_a_bad_token_waits_and_tells_the_operator_once(self) -> None:
        self.asana.faults = [401]
        with self.assertRaises(TrackerAccessDenied):
            self.c.tracker.workstreams()
        for _ in range(2):
            self.asana.faults = [401]
            self.assertEqual(self.tick()["status"], "tracker_refused")
        self.assertEqual(len({k for k, _ in self.alerts}), 1)
        self.assertNotIn("secret-token", json.dumps(self.alerts))

    def test_agents_never_see_hermes_secrets(self) -> None:
        env = clean_env({"PATH": "/bin", "ASANA_ACCESS_TOKEN": "a", "HERMES_ACCESS_TOKEN": "b", "NODE_AUTH_TOKEN": "c"})
        self.assertEqual(env, {"PATH": "/bin"})

    def test_relay_saves_nothing_until_a_new_snapshot_shows_it(self) -> None:
        folder = self.home / "relay"
        tracker = RelayTracker("P1", folder, clock=lambda: self.now)
        tasks = {"W1": TrackedTask("W1", "Work"), "T1": TrackedTask("T1", "Add the adder", NOTES, parent_id="W1")}
        comments: dict[str, list[str]] = {}

        def carry() -> int:
            files = list((folder / "requests").glob("*.json"))
            for file in files:
                r = json.loads(file.read_text())
                old = tasks[r["task_id"]]
                if r["op"] == "comment":
                    comments.setdefault(old.id, []).append(r["value"])
                else:
                    tasks[old.id] = TrackedTask(**{**old.__dict__, "notes" if r["op"] == "notes" else "completed": r["value"]})
                file.unlink()
            (folder / "snapshot.json").write_text(json.dumps({"project_id": "P1", "fetched_at": self.now.isoformat(), "tasks": RelayTracker.dump(list(tasks.values())), "comments": comments}))
            return len(files)
        self.c = self.build(tracker=tracker)
        self.assertEqual(self.tick()["status"], "tracker_unreachable")
        carry()
        self.assertEqual(self.tick()["status"], "claim_pending")
        self.assertEqual(self.seen, [])
        for _ in range(6):
            self.now += dt.timedelta(minutes=20)
            carry()
            self.tick()
        self.assertEqual((self.state(), tasks["T1"].completed, len(comments["T1"]), len(self.seen)), ("delivered", True, 1, 1))
        self.now += dt.timedelta(hours=2)
        with self.assertRaises(TrackerUnavailable):
            tracker.workstreams()


class BriefTests(Base):
    def row(self) -> dict:
        return build_brief(self.c)["rows"][0]

    def test_status_follows_evidence_and_one_success_is_not_nominal(self) -> None:
        self.assertEqual(build_brief(self.c)["rows"], [])
        self.c._read_backlog()
        self.assertEqual((self.row()["status"], self.row()["source"], self.row()["active"]), ("NO-GO", "reported in Asana", False))
        during: list[dict] = []
        self.steps = [lambda cwd, cancel: (during.append(self.row()), self.good(cwd, cancel))[1]]
        self.tick()
        self.assertTrue(during[0]["active"])
        after = self.row()
        self.assertEqual((after["status"], after["active"], after["source"]), ("CAUTION", False, "measured by Hermes"))
        self.assertIn("Merge the verified branch", after["remediation"])
        self.assertEqual(after["deliverables"][0]["checks"][0]["tests_run"], 2)

    def test_the_live_stage_is_what_the_run_has_recorded(self) -> None:
        seen: list[tuple] = []
        look = lambda: seen.append((self.row()["phase"], self.row()["attempt"], self.row()["active"]))
        build, plan, checks = self.good, self.c.providers["judge"].plan, verification.run_checks
        self.steps = [lambda cwd, cancel: (look(), self.bad(cwd, cancel))[1], lambda cwd, cancel: (look(), build(cwd, cancel))[1]]
        self.c.providers["judge"].plan = lambda *a, **k: (look(), plan(*a, **k))[1]
        with mock.patch.object(verification, "run_checks", lambda *a, **k: (look(), checks(*a, **k))[1]):
            self.tick()
        self.assertEqual(seen, [("build", 1, True), ("check", 1, True), ("build", 2, True), ("check", 2, True), ("review", 2, True)])
        self.assertEqual((self.row()["phase"], self.row()["active"]), ("", False))

    def test_notes_settle_a_section_that_names_two_statuses(self) -> None:
        both = "UNCONFIRMED / STANDBY"
        self.assertEqual(reported_status(both, "Status: STANDBY. Starts tomorrow."), "STANDBY")
        self.assertEqual(reported_status(both, "Status: NOMINAL."), "UNCONFIRMED")
        self.assertEqual(reported_status("NO-GO · Recovery", "Status: NOMINAL."), "NO-GO")

    def test_old_reports_become_unconfirmed(self) -> None:
        self.asana.add("W2", "Watch", section="NOMINAL · Monitor")
        self.c._read_backlog()
        self.now += dt.timedelta(hours=25)
        self.assertEqual({r["status"] for r in build_brief(self.c)["rows"]}, {"UNCONFIRMED"})

    def test_one_digest_a_day_at_eight_central(self) -> None:
        sent: dict[str, dict] = {}
        self.c.notify_fn = lambda k, p: sent.setdefault(k, p) is p
        self.c._read_backlog()
        self.now = dt.datetime(2026, 12, 23, 13, 59, tzinfo=dt.timezone.utc)
        self.assertFalse(send_digest(self.c))
        for minutes in (1, 60, 300):
            self.now += dt.timedelta(minutes=minutes)
            send_digest(self.c)
        self.assertEqual(list(sent), ["pmo-digest:2026-12-23"])
        self.now = dt.datetime(2027, 7, 1, 13, 0, tzinfo=dt.timezone.utc)  # 08:00 in summer time
        self.assertTrue(send_digest(self.c))

    def test_the_hash_ignores_only_hermes_own_block(self) -> None:
        self.assertEqual(contract_hash("n", NOTES), contract_hash("n", with_state(NOTES, {"State": "RUNNING"})))
        self.assertNotEqual(contract_hash("n", NOTES), contract_hash("n", NOTES.replace("Value: 50", "Value: 51")))
        self.assertEqual(parse_contract(NOTES, self.c.checks).problems, ())


class HubTests(Base):
    def test_alerts_really_leave_and_the_brief_needs_sign_in(self) -> None:
        from fastapi.testclient import TestClient
        from hermes.hub import create_hub_app
        from hermes.notifications import NotificationDispatcher

        sent: list[bytes] = []
        notifier = NotificationDispatcher(store=self.store, ntfy_topic_url="http://ntfy.test", http_post=lambda u, b, h, t: (sent.append(b), (200, ""))[1])
        cfg = {"tracker": "asana", "project_id": "P1", "workstreams": {"W1": "Demo"}, "agents": {},
               "checks": {"suite": {"argv": ["{python}", "-m", "unittest", "discover", "-s", "tests"]}}}
        self.steps = [self.bad]
        app = create_hub_app(store=self.store, allowed_roots=[self.home], providers=self.c.providers, operator_token="tok", notifier=notifier,
                             heartbeat_scheduler_enabled=True, worktree_root=self.home / "hubwt", pmo_config=cfg, pmo_tracker=self.c.tracker, clock=lambda: self.now)
        web = TestClient(app)
        self.assertEqual(web.get("/pmo/brief").status_code, 401)
        self.assertEqual(web.post("/pmo/tasks/T1/cancel").status_code, 401)
        auth = {"Authorization": "Bearer tok"}
        web.post("/heartbeat/Demo/enable", json={"enabled": True}, headers=auth)
        for _ in range(2):
            web.post("/heartbeat/Demo/tick", headers=auth)
        self.assertEqual(len(sent), 1)
        row = web.get("/pmo/brief", headers=auth).json()["rows"][0]
        self.assertEqual((row["status"], row["source"]), ("NO-GO", "measured by Hermes"))
        self.assertNotIn("tok", json.dumps(row).split())
        self.assertEqual(web.post("/pmo/tasks/T1/retry", headers=auth).json()["state"], "ready")
        self.assertEqual(web.post("/pmo/tasks/T1/complete", headers=auth).status_code, 404)
        self.assertIn("<h1>Hermes operations</h1>", web.get("/ops").text)


class SetupTests(unittest.TestCase):
    """The Mac setup, with a stand-in Asana and a stand-in agent program."""

    def setUp(self) -> None:
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.home = Path(tmp.name) / "home"
        self.asana = FakeAsana()
        self.asana.add("111", "Hermes PMO — Recover")
        self.asana.add("222", "Other")
        tool = Path(tmp.name) / "tool"
        tool.write_text("#!/bin/sh\necho READY\n")
        tool.chmod(0o755)
        self.agents = {n: {"family": n, "binary": str(tool), "execute_args": [], "review_args": []} for n in ("a", "b")}

    def run_setup(self, answers: list[str], token: str = "tok-1") -> dict:
        def connect(project_id, *, token):
            if not token:
                raise TrackerRejected("no token")
            return AsanaTracker(project_id, token=token, http=self.asana.http, sleep=lambda s: None)
        replies = iter(answers)
        with contextlib.redirect_stdout(io.StringIO()) as self.out:
            return connector.setup(self.home, ask=lambda q: next(replies), secret=lambda q: token, connect=connect, agents=self.agents, start=False)

    def test_it_writes_a_private_setup_that_the_controller_accepts(self) -> None:
        cfg = self.run_setup(["https://app.asana.com/1/9/project/P1/list".replace("P1", "555"), "1", "https://example.test/pull/6", ""])
        project = connector.REPO.name
        self.assertEqual((cfg["project_id"], cfg["workstreams"]), ("555", {"111": project}))
        self.assertEqual(cfg["standing_approval"], {project: {"paths": ["assurance", "tests"], "max_tasks_per_day": 3, "pause_after_failures": 2}})
        self.assertEqual({(self.home / f).stat().st_mode & 0o777 for f in ("private.json", "pmo.json")}, {0o600})
        self.assertNotIn("tok-1", (self.home / "pmo.json").read_text() + self.out.getvalue())
        store = HermesStore(self.home / "hermes.sqlite")
        self.addCleanup(store.close)
        self.assertTrue(store.get_heartbeat_state(project)["enabled"])
        key = json.loads((self.home / "private.json").read_text())["HERMES_ACCESS_TOKEN"]
        self.run_setup(["555", "2", "", ""], token="")  # running it again keeps the token and the key
        private = json.loads((self.home / "private.json").read_text())
        self.assertEqual((private["ASANA_ACCESS_TOKEN"], private["HERMES_ACCESS_TOKEN"]), ("tok-1", key))

    def test_it_stops_before_saving_when_something_is_wrong(self) -> None:
        silent = {**self.agents["a"], "binary": "/bin/false"}
        for answers, token, agents in ((["nonsense"], "t", None), (["555"], "", None), (["555", "9"], "t", None), (["555", "1", "", ""], "t", silent)):
            with self.subTest(answers=answers), self.assertRaises(SystemExit):
                self.agents["b"] = agents or self.agents["b"]
                self.run_setup(answers, token)
            self.assertFalse((self.home / "private.json").exists())

    def test_the_service_file_holds_no_secret(self) -> None:
        plist = plistlib.loads(plistlib.dumps(connector.service(self.home)))
        self.assertEqual(plist["ProgramArguments"][1:4], ["-m", "hermes.connect", "serve"])
        self.assertEqual(list(plist["EnvironmentVariables"]), ["PATH"])

    def test_reviewer_comes_from_another_vendor_when_there_is_one(self) -> None:
        pick = lambda *have: {a["family"] for a in connector.choose_agents(lambda b: b in have).values()}
        self.assertEqual((pick("claude", "codex"), pick("claude")), ({"anthropic", "openai"}, {"anthropic"}))
        self.assertEqual(len(connector.choose_agents(lambda b: b == "claude")), 2)
        with self.assertRaises(SystemExit):
            pick("codex")


if __name__ == "__main__":
    unittest.main()
