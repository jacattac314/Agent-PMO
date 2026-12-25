"""The run recorder: what counts as proof, and that a bad read never becomes a record."""

import datetime as dt
import json
import tempfile
import unittest
import urllib.parse
from pathlib import Path
from unittest import mock

from assurance.run_ledger import recorded_runs, summary
from hermes.github_readonly import GitHubReadOnlyClient
from hermes.providers import clean_env
from hermes.run_log import RunLog
from tests.test_pmo_delivery import Base

NOW = dt.datetime(2026, 12, 23, 6, 30, tzinfo=dt.timezone.utc)
SHA = "a" * 40
WATCH = {"workstream": "demo-hourly", "repo": "o/r", "branch": "work", "pr": 3, "author": "Bot", "checks": ["tests"], "since": "2026-12-23T04:00:00Z"}


class FakeGitHub:
    def __init__(self):
        self.commits, self.files, self.checks, self.reviews = [], {}, {}, []
        self.calls, self.down = [], False

    def commit(self, when="2026-12-23T04:10:00Z", sha=SHA, author="Bot", login="bot", files=("app.py",), parents=1):
        self.commits.insert(0, {"sha": sha, "commit": {"author": {"name": author}, "committer": {"date": when}},
                                "author": {"login": login} if login else None, "parents": [{}] * parents})
        self.files[sha] = [{"filename": f} for f in files]
        self.check(sha)

    def check(self, sha=SHA, name="tests", status="completed", conclusion="success"):
        rows = self.checks.setdefault(sha, [])
        rows.append({"id": len(rows) + 1, "name": name, "status": status, "conclusion": conclusion})

    def review(self, state="APPROVED", login="human", sha=SHA):
        self.reviews.append({"id": len(self.reviews) + 1, "state": state, "user": {"login": login}, "commit_id": sha})

    def get(self, url, headers, timeout):
        if self.down:
            raise OSError("offline")
        u = urllib.parse.urlparse(url)
        q = {k: v[0] for k, v in urllib.parse.parse_qs(u.query).items()}
        path = u.path.removeprefix("/repos/o/r/")
        self.calls.append(path)
        page = slice((int(q.get("page", 1)) - 1) * 100, int(q.get("page", 1)) * 100)
        if path == "commits":
            assert q["sha"] == "work"
            return 200, json.dumps([c for c in self.commits if q["since"] <= c["commit"]["committer"]["date"] <= q["until"]][page])
        if path.endswith("/check-runs"):
            return 200, json.dumps({"check_runs": self.checks.get(path.split("/")[1], [])[page]})
        if path == "pulls/3/reviews":
            return 200, json.dumps(self.reviews[page])
        return 200, json.dumps({"files": self.files[path.split("/")[1]]})


class ObserveTests(unittest.TestCase):
    def setUp(self):
        folder = tempfile.TemporaryDirectory()
        self.addCleanup(folder.cleanup)
        self.path = Path(folder.name) / "runs.sqlite"
        self.hub, self.now = FakeGitHub(), NOW

    def log(self, **change):
        return RunLog(self.path, watches=[{**WATCH, **change}], clock=lambda: self.now,
                      client=GitHubReadOnlyClient(allowed_repos={"o/r"}, token="", http_get=self.hub.get))

    def first(self, **change):
        """The outcome and reason of the 04:00 hour."""
        with mock.patch("hermes.run_log.record_run") as save:
            self.assertEqual(self.log(**change).observe()[0]["status"], "ok")
        call = next((c.kwargs for c in save.call_args_list if c.kwargs["run_id"] == "hour:2026-12-23T04:00:00Z"), None)
        return call and (call["outcome"], call["evidence"])

    def test_full_proof_is_verified_and_names_the_commit(self):
        self.hub.commit()
        self.hub.review()
        outcome, evidence = self.first()
        self.assertEqual(outcome, "verified")
        self.assertIn(f"https://github.com/o/r/commit/{SHA}", evidence)
        for path in ("hermes/static/ops.html", "web/site.css", "db/schema.sql", "ios/App.swift", "src/contest.py"):
            with self.subTest(path=path):
                self.hub = FakeGitHub()
                self.hub.commit(files=(path,))
                self.hub.review()
                self.assertEqual(self.first()[0], "verified")

    def test_each_missing_proof_is_unverified(self):
        def approved(**kw):
            self.hub.commit(**kw)
            self.hub.review()
        cases = {
            "no commit by Bot": lambda: approved(author="Jack"),
            "no commit by": lambda: approved(parents=2),
            "no product code changed": lambda: approved(files=(
                "README.md", "docs/a.py", "tests/a.py", "src/test_a.py", "src/a.test.ts", "conftest.py", "setup.py",
                ".github/a.sh", "config/a.json", "Dockerfile", "a.yml")),
            "no independent approval": lambda: self.hub.commit(),
            "no independent approval of": lambda: (self.hub.commit(), self.hub.review(login="bot")),
            "no independent approval of this": lambda: (self.hub.commit(), self.hub.review(sha="b" * 40)),
            "no independent approval of this commit": lambda: approved(login=None),
            "independent approval of this commit": lambda: (approved(), self.hub.review("CHANGES_REQUESTED", "other")),
            "independent approval": lambda: (approved(), self.hub.review("DISMISSED")),
        }
        for reason, arrange in cases.items():
            with self.subTest(reason=reason):
                self.hub = FakeGitHub()
                arrange()
                outcome, evidence = self.first()
                self.assertEqual(outcome, "unverified")
                self.assertIn(reason, evidence)

    def test_a_missing_check_or_no_setup_is_unverified(self):
        self.hub.commit()
        self.hub.review()
        self.assertEqual(self.first(checks=["other"])[0], "unverified")
        self.assertIn("no check is set up", self.first(checks=[])[1])

    def test_a_failed_check_is_failed_and_only_the_latest_result_counts(self):
        self.hub.commit()
        self.hub.review()
        self.hub.check(conclusion="failure")
        self.assertEqual(self.first()[0], "failed")
        self.hub.check()
        self.assertEqual(self.first()[0], "verified")
        self.hub.check(conclusion="skipped")
        self.assertEqual(self.first()[0], "failed")

    def test_a_running_check_waits_then_counts_as_missing(self):
        self.hub.commit()
        self.hub.review()
        self.hub.check(status="in_progress", conclusion=None)
        self.assertIsNone(self.first())
        self.now += dt.timedelta(hours=5)
        self.assertIn("no result for check tests", self.first()[1])

    def test_the_last_commit_is_judged_but_code_may_be_in_an_earlier_one(self):
        self.hub.commit(sha="c" * 40, when="2026-12-23T04:00:00Z")
        self.hub.commit(files=("README.md",), when="2026-12-23T04:59:59Z")
        self.hub.review()
        self.assertEqual(self.first()[0], "verified")
        self.hub.check(conclusion="failure")
        self.assertEqual(self.first()[0], "failed")

    def test_only_whole_settled_hours_are_recorded_once(self):
        self.hub.commit()
        self.hub.commit(sha="d" * 40, when="2026-12-23T05:00:00Z")
        log = self.log(since="2026-12-23T03:01:00Z")
        self.assertEqual(log.observe()[0]["recorded"], 1)  # 03:00 is partial and 05:00 has not settled
        self.assertEqual(recorded_runs(self.path, workstream="demo-hourly"), {"hour:2026-12-23T04:00:00Z"})
        calls = len(self.hub.calls)
        self.assertEqual(log.observe()[0]["recorded"], 0)
        self.assertEqual(len(self.hub.calls), calls)
        self.now += dt.timedelta(minutes=30)
        self.assertEqual(log.observe()[0]["recorded"], 1)

    def test_a_failed_read_records_nothing_and_is_retried(self):
        self.hub.commit()
        self.hub.down = True
        log = self.log()
        self.assertEqual(log.observe(), [{"workstream": "demo-hourly", "status": "not_read", "reason": "OSError"}])
        self.assertEqual(recorded_runs(self.path, workstream="demo-hourly"), set())
        self.hub.down = False
        self.assertEqual(log.observe()[0]["recorded"], 1)

    def test_results_past_the_first_page_are_read(self):
        self.hub.commit()
        for n in range(120):
            self.hub.check(name=f"extra-{n}")
            self.hub.review("COMMENTED")
            self.hub.commit(when="2026-12-23T04:30:00Z", sha=f"{n:040d}", author="Jack")
        self.hub.check(conclusion="failure")
        self.assertEqual(self.first()[0], "failed")
        self.hub.check()
        self.hub.review()
        self.assertEqual(self.first()[0], "verified")

    def test_an_unclear_watch_is_refused(self):
        for change in ({"pr": True}, {"pr": 0}, {"checks": "tests"}, {"author": ""}, {"since": "2026-12-23T04:00:00"}, {"extra": 1}):
            with self.subTest(change=change), self.assertRaises(ValueError):
                self.log(**change)
        with self.assertRaises(ValueError):
            RunLog(self.path, watches=[WATCH, WATCH])

    def test_report_counts_the_streak(self):
        self.now += dt.timedelta(minutes=30)
        log = self.log()
        log.observe()
        row = log.report(["Demo"])[1]
        self.assertEqual((row["last_24_hours"]["unverified"], row["since_last_verified"], row["escalate"]), (2, 2, True))


class ControllerRecordsRunsTests(Base):
    def test_agents_never_see_the_github_token(self):
        self.assertEqual(clean_env({"HERMES_GITHUB_READONLY_TOKEN": "x", "PATH": "p"}), {"PATH": "p"})

    def setUp(self):
        super().setUp()
        self.ledger = self.home / "runs.sqlite"
        self.c = self.build(run_log=RunLog(self.ledger, clock=lambda: self.now))

    def counts(self):
        s = summary(self.ledger, workstream="Demo", now=self.now)
        return s["verified"], s["failed"], s["unverified"]

    def test_failed_then_verified_attempts_are_recorded_once(self):
        self.steps = [self.bad, self.good]
        self.assertEqual(self.tick()["status"], "delivered")
        self.assertEqual(self.counts(), (1, 1, 0))
        self.tick()
        self.assertEqual(self.counts(), (1, 1, 0))

    def test_a_stopped_attempt_is_unverified(self):
        def crash(cwd, cancel):
            raise RuntimeError("hub fault")
        self.steps = [crash, self.good]
        self.assertEqual(self.tick()["status"], "internal_error")
        self.assertEqual(self.counts(), (0, 0, 0))  # still marked running, so not judged yet
        self.tick()
        self.assertEqual(self.counts(), (1, 0, 1))

    def test_a_broken_ledger_never_stops_delivery(self):
        self.ledger.write_text("not a database, just a long enough line of text to be refused")
        self.assertEqual(self.tick()["status"], "delivered")
        self.assertIn("pmo_runs_not_recorded", [e["event_type"] for e in self.store.list_audit()])


if __name__ == "__main__":
    unittest.main()
