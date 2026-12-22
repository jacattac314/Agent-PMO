"""One run: agents work alone, argue, revise, vote, and the winner is checked. Every event is emitted because
the thing it describes happened, at the moment it happened."""
from __future__ import annotations

import ast
import functools
import json
import re
import resource
import subprocess
import sys
import tempfile
import threading
import time
import uuid
from concurrent.futures import ThreadPoolExecutor
from datetime import datetime, timezone
from pathlib import Path

import agents as agents_module
from agents import AgentError, Cancelled, ROSTER

HERE = Path(__file__).parent
PROJECT = HERE / "project"
SPEC = (PROJECT / "SPEC.md").read_text(encoding="utf-8")
CHECK_NAMES = [n[4 + 6:].replace("_", " ") for n in re.findall(r"^def check_\w+", (PROJECT / "checks.py").read_text(encoding="utf-8"), re.M)]
SAFE_IMPORTS = {"__future__", "collections", "dataclasses", "functools", "itertools", "operator", "typing", "copy", "math"}
CODE_RULE = "Reply with one ```python code block holding the complete solution and nothing else."
MAX_VOTE_ROUNDS = 2


class Run:
    def __init__(self, names, goal="", ask=agents_module.ask, on_done=None):
        self.id = uuid.uuid4().hex[:12]
        self.names, self.goal, self.ask, self.on_done = list(names), goal, ask, on_done
        self.events, self.cond, self.cancel_flag = [], threading.Condition(), threading.Event()
        self.t0, self.started, self.over = time.monotonic(), datetime.now(timezone.utc).isoformat(timespec="seconds"), False
        self.live, self.stats = list(names), {n: {"seconds": 0.0, "tokens": 0, "cost": 0.0, "calls": 0} for n in names}
        self.draft, self.final, self.lock = {}, {}, threading.Lock()

    def emit(self, event, **data):
        with self.cond:
            if self.over:
                return
            self.events.append({"id": len(self.events) + 1, "t": round(time.monotonic() - self.t0, 3), "event": event, "data": data})
            self.over = event in ("run.finished", "run.failed", "run.cancelled")
            self.cond.notify_all()

    def stream(self, after=0):
        while True:
            with self.cond:
                while len(self.events) <= after and not self.over:
                    if not self.cond.wait(10):
                        break
                batch, over = self.events[after:], self.over
            if not batch and not over:
                yield None
            for e in batch:
                yield e
            after += len(batch)
            if over and after >= len(self.events):
                return

    def cancel(self):
        self.cancel_flag.set()

    def start(self, chat=False):
        self.emit("run.started", run=self.id, goal=self.goal, mode="chat" if chat else "contest",
                  agents=[{"id": n, **{k: ROSTER[n][k] for k in ("label", "family", "shade") if k in ROSTER[n]}} for n in self.names])
        threading.Thread(target=self._guarded, args=(self._chat if chat else self._contest,), daemon=True).start()
        return self

    def _guarded(self, body):
        try:
            body()
        except Cancelled:
            self.emit("run.cancelled")
        except AgentError as e:
            self.emit("run.failed", reason=str(e))
        except Exception as e:  # the page must always get a last event, or it would spin forever
            self.emit("run.failed", reason=f"Hermes hit an error: {type(e).__name__}")
            raise
        finally:
            if self.on_done:
                self.on_done(self)

    # ---- agents

    def _call(self, name, stage, prompt, keep_text=False):
        self.emit("agent.started", agent=name, stage=stage)
        start, pending, last = time.monotonic(), [0, 0], [0.0]

        def flush(force=False):
            now = time.monotonic()
            if (pending[0] or pending[1]) and (force or now - last[0] > .15):
                self.emit("agent.delta", agent=name, chars=pending[0], thinking=pending[1])
                pending[:], last[0] = [0, 0], now

        def on_text(piece, thinking):
            pending[1 if thinking else 0] += len(piece)
            if keep_text and not thinking:
                self.emit("reply.delta", agent=name, text=piece)
            flush()

        try:
            out = self.ask(name, prompt, on_text, self.cancel_flag)
        except AgentError as e:
            self.live.remove(name)
            self.emit("agent.failed", agent=name, stage=stage, reason=str(e))
            return None
        flush(True)
        took, s = time.monotonic() - start, self.stats[name]
        s["seconds"], s["calls"] = s["seconds"] + took, s["calls"] + 1
        s["tokens"] += out["tokens"] or 0
        s["cost"] += out["cost"] or 0
        self.emit("agent.finished", agent=name, stage=stage, seconds=round(took, 1), tokens=out["tokens"])
        return out["text"]

    def _all(self, stage, prompt_for, landed=lambda name, text: None):
        """Ask every agent still in the run at the same time. landed() is called as each reply arrives."""
        def one(n, prompt):
            text = self._call(n, stage, prompt)
            if text is not None:
                landed(n, text)
            return text

        with ThreadPoolExecutor(len(self.live)) as pool:
            jobs = {n: pool.submit(one, n, prompt_for(n)) for n in list(self.live)}
            out = {n: j.result() for n, j in jobs.items()}
        return {n: t for n, t in out.items() if t is not None}

    # ---- the two kinds of run

    def _chat(self):
        text = self._call(self.names[0], "answer", self.goal, keep_text=True)
        if text is None:
            raise AgentError("the only agent on this run failed")
        self.emit("run.finished", verified=False)

    def _contest(self):
        for n, text in self._all("draft", lambda n: f"{SPEC}\n{CODE_RULE}").items():
            self._keep(self.draft, n, text)
        if not self.draft:
            raise AgentError("no agent produced a solution")
        self.final = dict(self.draft)
        choice = next(iter(self.final))
        if len(self.live) > 1:
            choice = self._debate()
        if choice is None:
            self.emit("consensus.failed", reason="the agents didn't settle on one solution")
        verified = choice is not None and self._verify(choice)
        table = self._standings(choice if verified else None)
        self.emit("standings", rows=table, total=len(CHECK_NAMES))
        self.emit("reply.delta", text=self._summary(choice, verified, table))
        self.emit("run.finished", verified=verified, choice=choice)

    def _keep(self, store, name, text):
        code = extract(text)
        if code:
            store[name] = code
        elif name not in self.draft:
            self.live.remove(name)
            self.emit("agent.failed", agent=name, stage="draft", reason="its reply had no usable code")

    def _debate(self):
        order = [n for n in self.names if n in self.final]

        def others(n):
            return "\n\n".join(f"### Solution {order.index(o) + 1}\n```python\n{self.final[o]}```" for o in order if o != n)

        self.emit("debate.started")
        reviews = self._all("review", lambda n: f"{SPEC}\nOther engineers wrote these solutions. Find the inputs where each one breaks the spec. "
                            f"Write at most 120 words per solution, under its heading. If one is right, say so.\n\n{others(n)}")
        self.emit("collaboration.started")
        notes = "\n\n".join(f"### Review by engineer {order.index(n) + 1}\n{t}" for n, t in reviews.items())
        revised = self._all("revise", lambda n: f"{SPEC}\nYour current solution is Solution {order.index(n) + 1}:\n```python\n{self.final[n]}```\n\n"
                            f"Reviews of everyone's work:\n\n{notes}\n\nFix anything the reviews got right about yours. Ignore anything they got wrong. {CODE_RULE}")
        for n, text in revised.items():
            self._keep(self.final, n, text)
        # Evidence before opinion: agents argued that working rivals were broken until the results were on the ballot
        passed = {o: sum(run_check(self.final[o], c) for c in CHECK_NAMES) for o in order}
        for o in order:
            self.emit("candidate.checked", agent=o, passed=passed[o], total=len(CHECK_NAMES), size=size(self.final[o]))
        reasons = ""
        for round_no in range(1, MAX_VOTE_ROUNDS + 1):
            listing = "\n\n".join(f"### Solution {i + 1} (passed {passed[o]} of {len(CHECK_NAMES)} checks, {size(self.final[o])} characters)\n```python\n{self.final[o]}```" for i, o in enumerate(order))
            votes = {}

            def count(n, text, votes=votes, round_no=round_no):
                m = re.search(r"VOTE:\s*(\d+)", text)
                if m and 1 <= int(m[1]) <= len(order):
                    votes[n] = order[int(m[1]) - 1]
                    self.emit("agent.vote", agent=n, choice=votes[n], round=round_no, reason=text.strip()[:300])

            voters = self._all("vote", lambda n: f"{SPEC}\nPick the one solution to ship. Hermes ran the same checks on each. The most checks passed wins. "
                               f"On a tie, the fewest characters wins. Use the numbers in the headings, not taste.\n\n{listing}\n{reasons}\nReply with one line: VOTE: <number> because <reason in under 25 words>", count)
            if len(self.live) > 1 and set(votes) == set(self.live) and len(set(votes.values())) == 1:
                choice = next(iter(votes.values()))
                self.emit("consensus.reached", choice=choice, round=round_no)
                return choice
            reasons = "\nThe last vote was split:\n" + "\n".join(f"- {t.strip()[:300]}" for t in voters.values())
        return None

    def _verify(self, name):
        self.emit("verify.started", choice=name, total=len(CHECK_NAMES))
        passed = 0
        for i, check in enumerate(CHECK_NAMES, 1):
            if self.cancel_flag.is_set():
                raise Cancelled
            ok = run_check(self.final[name], check)
            passed += ok
            self.emit("check.result", name=check, ok=ok, done=i, total=len(CHECK_NAMES))
        self.emit("verify.passed" if passed == len(CHECK_NAMES) else "verify.failed", passed=passed, total=len(CHECK_NAMES))
        return passed == len(CHECK_NAMES)

    def _standings(self, shipped):
        def score(code):
            return sum(seen_check(code, c) for c in CHECK_NAMES) if code else 0

        rows = [{"agent": n, "label": ROSTER[n]["label"], "draft": score(self.draft.get(n)), "final": score(self.final.get(n)),
                 "seconds": round(self.stats[n]["seconds"], 1), "tokens": self.stats[n]["tokens"], "shipped": n == shipped,
                 "finished": n in self.live} for n in self.names]
        rows.sort(key=lambda r: (-r["final"], -r["draft"], r["seconds"]))
        for i, r in enumerate(rows):
            r["rank"] = i + 1
        return rows

    def _summary(self, choice, verified, table):
        total = len(CHECK_NAMES)
        if choice is None:
            return "The agents didn't agree on one solution, so nothing was shipped."
        won = next(r for r in table if r["agent"] == choice)
        if not verified:
            return f"{won['label']}'s solution was picked but passed only {won['final']} of {total} checks, so it isn't verified."
        return f"{won['label']}'s solution was picked and passed all {total} checks."

    def record(self):
        return {"run": self.id, "started": self.started, "goal": self.goal, "source": "real agents",
                "events": self.events, "stats": self.stats, "drafts": self.draft, "finals": self.final}


def size(code):
    """Length without comments, docstrings or layout, so agents compare a measured number and not a guess."""
    tree = ast.parse(code)
    for n in ast.walk(tree):
        if isinstance(n, (ast.Module, ast.FunctionDef)) and ast.get_docstring(n, clean=False) is not None:
            n.body = n.body[1:] or [ast.Pass()]
    return len(re.sub(r"\s+", "", ast.unparse(tree)))


def extract(text):
    blocks = re.findall(r"```(?:python)?\s*\n(.*?)```", text, re.S)
    code = max(blocks, key=len) if blocks else text
    return code if screen(code) else None


def screen(code):
    """Refuse code that reaches for anything a pure function doesn't need. This is a filter, not a sandbox."""
    try:
        tree = ast.parse(code)
    except (SyntaxError, ValueError):
        return False
    if not any(isinstance(n, ast.FunctionDef) and n.name == "standings" for n in tree.body):
        return False
    for n in ast.walk(tree):
        if isinstance(n, ast.Import) and any(a.name.split(".")[0] not in SAFE_IMPORTS for a in n.names):
            return False
        if isinstance(n, ast.ImportFrom) and (n.level or (n.module or "").split(".")[0] not in SAFE_IMPORTS):
            return False
        if isinstance(n, ast.Name) and n.id in {"open", "exec", "eval", "compile", "input", "breakpoint", "globals", "vars", "getattr", "setattr"}:
            return False
        if isinstance(n, (ast.Attribute, ast.Name)):
            word = n.attr if isinstance(n, ast.Attribute) else n.id
            if word.startswith("__") and word not in {"__name__"}:
                return False
    return True


def _limits():
    resource.setrlimit(resource.RLIMIT_CPU, (5, 5))
    resource.setrlimit(resource.RLIMIT_FSIZE, (0, 0))


def run_check(code, name):
    with tempfile.TemporaryDirectory() as d:
        path = Path(d) / "solution.py"
        path.write_text(code, encoding="utf-8")
        try:
            return subprocess.run([sys.executable, "-I", "-B", str(PROJECT / "checks.py"), str(path), name], cwd=d, env={}, timeout=10,
                                  capture_output=True, preexec_fn=_limits).returncode == 0
        except subprocess.TimeoutExpired:
            return False


seen_check = functools.lru_cache(maxsize=1024)(run_check)  # for scoring only. Verification always runs the checks afresh.


if __name__ == "__main__":
    picked = sys.argv[1:] or [n for n in ROSTER if agents_module.available(n)]
    run = Run(picked, "Build the league standings function").start()
    for ev in run.stream():
        if ev and ev["event"] != "agent.delta":
            print(f"{ev['t']:7.1f}s  {ev['event']:<22} {json.dumps(ev['data'])[:150]}", flush=True)
    out = HERE / "recordings" / f"{run.id}.json"
    out.write_text(json.dumps(run.record(), indent=1), encoding="utf-8")
    print("saved", out)
