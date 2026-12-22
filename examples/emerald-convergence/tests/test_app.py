"""python3 -m unittest discover tests. Agents here are stand-ins, injected through the same function the real ones use."""
import http.client
import json
import sys
import threading
import time
import unittest
from http.server import BaseHTTPRequestHandler, HTTPServer
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT))
sys.dont_write_bytecode = True
import agents  # noqa: E402
import contest  # noqa: E402
import server  # noqa: E402

GOOD = (ROOT / "project" / "reference.py").read_text(encoding="utf-8")
BAD = "def standings(results):\n    return []\n"


def stand_in(code=GOOD, vote=lambda name: "VOTE: 1 because it is right", fail=(), slow=0.0, stages=None):
    def ask(name, prompt, on_text, cancel, timeout=240):
        end = time.monotonic() + slow
        while time.monotonic() < end:
            if cancel.is_set():
                raise agents.Cancelled
            time.sleep(.01)
        if name in fail:
            raise agents.AgentError("temporarily unavailable")
        text = vote(name) if "Reply with one line: VOTE" in prompt else "Looks right." if "Find the inputs" in prompt else f"```python\n{code(name) if callable(code) else code}```" if "code block" in prompt else "Hello there, streamed."
        for i in range(0, len(text), 400):
            on_text(text[i:i + 400], False)
        return {"text": text, "tokens": 5, "cost": 0}
    return ask


def play(names, **kw):
    run = contest.Run(names, "test", ask=stand_in(**kw)).start()
    return [e for e in run.stream() if e]


def kinds(events):
    return [e["event"] for e in events]


class Project(unittest.TestCase):
    def test_every_check_can_be_passed_and_can_fail(self):
        self.assertEqual([c for c in contest.CHECK_NAMES if not contest.run_check(GOOD, c)], [])
        self.assertGreater(sum(not contest.run_check(BAD, c) for c in contest.CHECK_NAMES), 8)

    def test_recalculating_the_mini_table_is_caught(self):
        # the most likely wrong answer: overall goal difference before results between the teams
        wrong = GOOD.replace('-mini["points"], -mini["gd"], -r["gd"]', '-r["gd"], -mini["points"], -mini["gd"]')
        self.assertNotEqual(wrong, GOOD)
        self.assertFalse(contest.run_check(wrong, "head to head first"))

    def test_unsafe_code_is_refused(self):
        for line in ("import os", "from subprocess import run", "open('x')", "eval('1')", "().__class__", "from . import x"):
            self.assertIsNone(contest.extract(f"```python\n{line}\ndef standings(r):\n    return []\n```"), line)

    def test_size_ignores_comments_and_layout(self):
        long = "def standings(r):\n    'what it does'\n    # note\n    return  []\n"
        self.assertEqual(contest.size(long), contest.size("def standings(r): return []"))

    def test_endless_code_is_stopped(self):
        self.assertFalse(contest.run_check("def standings(r):\n    while True: pass\n", "empty"))


class Contest(unittest.TestCase):
    def test_one_agent_is_checked_without_a_consensus(self):
        k = kinds(play(["local"]))
        self.assertNotIn("consensus.reached", k)
        self.assertIn("verify.passed", k)

    def test_two_and_three_agents_agree_and_pass(self):
        for names in (["haiku", "local"], ["haiku", "gemini", "local"]):
            k = kinds(play(names))
            order = ["debate.started", "collaboration.started", "consensus.reached", "verify.started", "verify.passed", "standings", "run.finished"]
            self.assertEqual(sorted(order, key=k.index), order)

    def test_a_split_vote_runs_two_rounds_then_ships_nothing(self):
        e = play(["haiku", "local"], vote=lambda n: "VOTE: 1 because" if n == "haiku" else "VOTE: 2 because")
        self.assertEqual({x["data"]["round"] for x in e if x["event"] == "agent.vote"}, {1, 2})
        self.assertIn("consensus.failed", kinds(e))
        self.assertNotIn("verify.started", kinds(e))
        self.assertFalse(any(r["shipped"] for x in e if x["event"] == "standings" for r in x["data"]["rows"]))

    def test_agreeing_on_wrong_code_is_not_verified(self):
        e = play(["haiku", "local"], code=BAD)
        self.assertIn("verify.failed", kinds(e))
        self.assertFalse(e[-1]["data"]["verified"])

    def test_a_failed_agent_is_dropped_and_the_rest_finish(self):
        e = play(["haiku", "codex", "local"], fail={"codex"})
        self.assertIn("agent.failed", kinds(e))
        self.assertIn("verify.passed", kinds(e))
        rows = next(x for x in e if x["event"] == "standings")["data"]["rows"]
        self.assertEqual((rows[-1]["agent"], rows[-1]["finished"]), ("codex", False))

    def test_all_agents_failing_ends_the_run(self):
        self.assertEqual(play(["haiku", "local"], fail={"haiku", "local"})[-1]["event"], "run.failed")

    def test_standings_rank_by_checks_first(self):
        e = play(["haiku", "local"], code=lambda n: GOOD if n == "local" else BAD, vote=lambda n: "VOTE: 2 because")
        rows = next(x for x in e if x["event"] == "standings")["data"]["rows"]
        self.assertEqual([r["agent"] for r in rows], ["local", "haiku"])
        self.assertTrue(rows[0]["shipped"])

    def test_stopping(self):
        run = contest.Run(["haiku", "local"], "test", ask=stand_in(slow=5)).start()
        threading.Timer(.2, run.cancel).start()
        t = time.monotonic()
        self.assertEqual([e for e in run.stream() if e][-1]["event"], "run.cancelled")
        self.assertLess(time.monotonic() - t, 1.5)


class Agents(unittest.TestCase):
    def test_a_real_process_streams_stops_and_reports_errors(self):
        def go(code, cancel=None, timeout=5):
            got = []
            handle = lambda line, out, say: (out["parts"].append(line), say(line, False))  # noqa: E731
            out = agents._process([sys.executable, "-u", "-c", code], "hi", lambda s, t: got.append(time.monotonic()), cancel or threading.Event(), timeout, handle)
            return out, got
        out, got = go("import time;print('a',flush=True);time.sleep(.4);print('b')")
        self.assertEqual(out["text"], "a\nb")
        self.assertGreater(got[1] - got[0], .3)
        stop = threading.Event()
        threading.Timer(.3, stop.set).start()
        with self.assertRaises(agents.Cancelled):
            go("import time;time.sleep(20)", stop)
        with self.assertRaisesRegex(agents.AgentError, "timed out"):
            go("import time;time.sleep(20)", timeout=.3)
        with self.assertRaisesRegex(agents.AgentError, "no quota"):
            go("import sys;sys.exit('no quota')")

    def test_the_local_model_client(self):
        class Fake(BaseHTTPRequestHandler):
            def log_message(self, *a):
                pass

            def do_POST(self):
                self.rfile.read(int(self.headers["Content-Length"]))
                self.send_response(200)
                self.end_headers()
                for m in ({"message": {"thinking": "hm"}}, {"message": {"content": "po"}}, {"message": {"content": "ng"}}, {"done": True, "eval_count": 7}):
                    self.wfile.write(json.dumps(m).encode() + b"\n")

        s = HTTPServer(("127.0.0.1", 0), Fake)
        threading.Thread(target=s.handle_request, daemon=True).start()
        got = []
        out = agents._ollama({"model": "m", "url": f"http://127.0.0.1:{s.server_address[1]}"}, "hi", lambda t, k: got.append((t, k)), threading.Event(), 5)
        s.server_close()
        self.assertEqual((out["text"], out["tokens"], got), ("pong", 7, [("hm", True), ("po", False), ("ng", False)]))


class Server(unittest.TestCase):
    def setUp(self):
        self.s = server.serve(0)
        self.port = self.s.server_address[1]
        self.old = (server.Handler.ask, server.Handler.available, server.save)
        server.Handler.ask, server.Handler.available = staticmethod(stand_in()), staticmethod(lambda n: n != "grok")
        server.save = lambda run: None
        server.RUNS.clear()
        threading.Thread(target=self.s.serve_forever, daemon=True).start()

    def tearDown(self):
        server.Handler.ask, server.Handler.available = map(staticmethod, self.old[:2])
        server.save = self.old[2]
        self.s.shutdown()
        self.s.server_close()

    def call(self, method, path, body=None, headers=None):
        c = http.client.HTTPConnection("127.0.0.1", self.port, timeout=10)
        c.request(method, path, None if body is None else json.dumps(body), headers or {})
        r = c.getresponse()
        return r.status, r.read().decode()

    def test_a_streamed_reply_and_resuming_it(self):
        code, body = self.call("POST", "/chat/send", {"message": "hi", "agents": ["local"]})
        self.assertEqual(code, 200)
        path = f"/chat/runs/{json.loads(body)['run']}/stream"
        events = [json.loads(x[6:]) for x in self.call("GET", path)[1].splitlines() if x.startswith("data: ")]
        self.assertEqual("".join(e["data"]["text"] for e in events if e["event"] == "reply.delta"), "Hello there, streamed.")
        self.assertEqual((events[-1]["event"], events[-1]["data"]["verified"]), ("run.finished", False))
        again = self.call("GET", path, headers={"Last-Event-ID": "3"})[1]
        self.assertTrue(again.startswith("id: 4\n"))

    def test_bad_requests(self):
        for body, code in (({"message": "", "agents": ["local"]}, 400), ({"message": "x", "agents": ["nobody"]}, 400), ({"message": "x", "agents": "local"}, 400), ([], 400), ({"message": "x", "agents": ["grok"]}, 503)):
            self.assertEqual(self.call("POST", "/chat/send", body)[0], code, body)
        self.assertEqual(self.call("GET", "/chat/runs/000000000000/stream")[0], 404)
        self.assertEqual(self.call("GET", "/../agents.py")[0], 404)

    def test_other_sites_are_refused(self):
        self.assertEqual(self.call("POST", "/chat/send", {"message": "x", "agents": ["local"]}, {"Origin": "https://example.com"})[0], 403)
        self.assertEqual(self.call("GET", "/recordings", headers={"Host": "example.com"})[0], 403)


if __name__ == "__main__":
    unittest.main()
