"""Record real runs in `assurance/run_ledger.py`: Hermes's own attempts, and outside hourly automations as GitHub shows them.

Nothing here reads what an agent says about its run. An hour counts as verified only if GitHub shows a new commit by that
automation that changes code, every named check passing on that exact commit, and an approval of it from another account.
If GitHub cannot be read, nothing is recorded and the next heartbeat tries again.
"""

from __future__ import annotations

import datetime as dt
from pathlib import Path
from typing import Any, Callable
from urllib.parse import urlencode

from assurance.run_ledger import failure_streak, needs_escalation, record_run, recorded_runs, summary
from hermes.github_readonly import GitHubReadOnlyClient
from hermes.pmo_records import iso

HOUR = dt.timedelta(hours=1)
SETTLE = HOUR  # an hour is judged once it has been over this long, so its checks can finish
GIVE_UP = 6 * HOUR  # after this, a check that still has no result counts as missing
LOOKBACK = dt.timedelta(days=7)
FIELDS = {"workstream", "repo", "branch", "pr", "author", "checks", "since"}
ATTEMPTS = {"verified": "verified", "failed": "failed"}  # interrupted, cancelled and unavailable prove nothing either way


def _time(text: str) -> dt.datetime:
    value = dt.datetime.fromisoformat(text.replace("Z", "+00:00"))
    if value.utcoffset() is None:
        raise ValueError("a time needs a time zone")
    return value.astimezone(dt.timezone.utc)


CODE = set("c cc cjs cpp cs css go h hpp html java js jsx kt lua m mjs mm php ps1 py rb rego rs scss sh sql svelte swift ts tsx vue".split())


def _is_code(path: str) -> bool:
    """Product source only. Tests, settings and documents alone are not progress."""
    parts = path.lower().split('/')
    if any(not p or p.startswith('.') or p in {'docs', 'doc', 'tests', 'test', '__tests__', 'fixtures'} for p in parts) or '\\' in path:
        return False
    name = parts[-1]
    stem, sep, ext = name.rpartition('.')
    if not sep or stem.startswith('test_') or stem.endswith(('_test', '.test', '.spec')) or stem in {'conftest', 'setup'}:
        return False
    return ext in CODE


def _checked(watch: dict[str, Any]) -> dict[str, Any]:
    """An unclear watch stops the hub, because a wrong one would record wrong results."""
    if set(watch) != FIELDS or not all(isinstance(watch[k], str) and watch[k].strip() for k in FIELDS - {"pr", "checks"}):
        raise ValueError(f"a run watch needs exactly these settings: {', '.join(sorted(FIELDS))}")
    if type(watch["pr"]) is not int or watch["pr"] < 1:
        raise ValueError("a run watch needs a pull request number")
    if not isinstance(watch["checks"], list) or not all(isinstance(c, str) and c.strip() for c in watch["checks"]):
        raise ValueError("a run watch needs a list of check names, which may be empty")
    return {**watch, "since": _time(watch["since"])}


class RunLog:
    def __init__(self, path: str | Path, *, watches: list[dict[str, Any]] | None = None, client: GitHubReadOnlyClient | None = None,
                 clock: Callable[[], dt.datetime] | None = None) -> None:
        self.path = Path(path)
        self.watches = [_checked(w) for w in watches or []]
        names = [w["workstream"] for w in self.watches]
        if len(set(names)) != len(names):
            raise ValueError("each run watch needs its own workstream name")
        self.client = client or GitHubReadOnlyClient(allowed_repos={w["repo"] for w in self.watches})
        self.clock = clock or (lambda: dt.datetime.now(dt.timezone.utc))

    # ---- Hermes's own attempts ----

    def attempts(self, project: str, runs: list[dict[str, Any]]) -> int:
        """Record each finished attempt once. The outcome is Hermes's own verification, not the agent's report."""
        known, new = recorded_runs(self.path, workstream=project), 0
        for r in runs:
            if r["state"] == "running" or r["run_id"] in known:
                continue
            proof = f"commit {r['commit_sha'] or 'none'}; task {r['task_id']}; {r['state']}" + (f": {r['failure_kind']}" if r["failure_kind"] else "")
            new += record_run(self.path, workstream=project, run_id=r["run_id"], started_at=r["started_at"],
                              outcome=ATTEMPTS.get(r["state"], "unverified"), evidence=proof)
        return new

    # ---- outside automations ----

    def observe(self) -> list[dict[str, Any]]:
        out = []
        for w in self.watches:
            try:
                out.append({"workstream": w["workstream"], **self._observe(w)})
            except Exception as exc:  # a fault in one watch must not stop delivery or the other watches
                out.append({"workstream": w["workstream"], "status": "not_read", "reason": type(exc).__name__})
        return out

    def _observe(self, w: dict[str, Any]) -> dict[str, Any]:
        now = self.clock().astimezone(dt.timezone.utc)
        slot = max(w["since"], now - LOOKBACK).replace(minute=0, second=0, microsecond=0)
        if slot < max(w["since"], now - LOOKBACK):
            slot += HOUR  # only whole hours are judged
        known, due = recorded_runs(self.path, workstream=w["workstream"]), []
        while slot + HOUR + SETTLE <= now:
            if f"hour:{iso(slot)}" not in known:
                due.append(slot)
            slot += HOUR
        if not due:
            return {"status": "ok", "recorded": 0, "waiting": 0}
        commits = self._commits(w, due[0], due[-1] + HOUR)
        recorded = waiting = 0
        for slot in due:
            mine = [c for c in commits if slot <= _time(c["commit"]["committer"]["date"]) < slot + HOUR]
            verdict = self._judge(w, mine, last_chance=now - slot >= GIVE_UP)
            if verdict is None:
                waiting += 1
                continue
            recorded += record_run(self.path, workstream=w["workstream"], run_id=f"hour:{iso(slot)}", started_at=slot,
                                   outcome=verdict[0], evidence=verdict[1])
        return {"status": "ok", "recorded": recorded, "waiting": waiting}

    def _pages(self, path: str, key: str = "", **query: Any) -> list[dict[str, Any]]:
        found: list[dict[str, Any]] = []
        for page in range(1, 51):
            reply = self.client._get_json(f"{path}?{urlencode({**query, 'per_page': 100, 'page': page})}")
            rows = reply[key] if key else reply
            found += rows
            if len(rows) < 100:
                return found
        raise RuntimeError("too many pages to read completely")

    def _commits(self, w: dict[str, Any], start: dt.datetime, end: dt.datetime) -> list[dict[str, Any]]:
        """The automation's own commits, newest first. Merges bring in other work, so they do not count."""
        repo = self.client._validate_repo(w["repo"])
        rows = self._pages(f"/repos/{repo}/commits", sha=w["branch"], since=iso(start), until=iso(end))
        return [c for c in rows if c["commit"]["author"]["name"] == w["author"] and len(c["parents"]) == 1]

    def _judge(self, w: dict[str, Any], commits: list[dict[str, Any]], *, last_chance: bool) -> tuple[str, str] | None:
        """The outcome of one hour and the reason, or None while its checks are still running."""
        if not commits:
            return "unverified", f"no commit by {w['author']} on {w['branch']}; GitHub cannot show whether the automation ran"
        repo, head = w["repo"], commits[0]
        sha = head["sha"]
        proof = f"https://github.com/{repo}/commit/{sha}"
        latest: dict[str, dict[str, Any]] = {}
        for c in sorted(self._pages(f"/repos/{repo}/commits/{sha}/check-runs", "check_runs"), key=lambda c: c["id"]):
            latest[c["name"]] = c
        named = {name: latest.get(name) for name in w["checks"]}
        if any(c and c["status"] != "completed" for c in named.values()) and not last_chance:
            return None
        failed = [n for n, c in named.items() if c and c["status"] == "completed" and c["conclusion"] != "success"]
        if failed:
            return "failed", f"{proof}; check did not pass: {', '.join(failed)}"
        gaps = [f"no result for check {n}" for n, c in named.items() if not c or c["status"] != "completed"]
        if not named:
            gaps.append("no check is set up")
        if not any(_is_code(f) for c in commits for f in self._files(repo, c["sha"])):
            gaps.append("no product code changed")
        if not self._approved(w, head):
            gaps.append("no independent approval of this commit")
        if gaps:
            return "unverified", f"{proof}; {'; '.join(gaps)}"
        return "verified", f"{proof}; passed: {', '.join(named)}; approved by another account"

    def _files(self, repo: str, sha: str) -> list[str]:
        return [f["filename"] for f in self.client._get_json(f"/repos/{repo}/commits/{sha}").get("files", [])]

    def _approved(self, w: dict[str, Any], head: dict[str, Any]) -> bool:
        author = (head.get("author") or {}).get("login")
        if not author:
            return False  # without an account for the author, nobody can be shown to be someone else
        verdicts: dict[str, str] = {}
        for r in sorted(self._pages(f"/repos/{w['repo']}/pulls/{w['pr']}/reviews"), key=lambda r: r["id"]):
            if r.get("user") and r["commit_id"] == head["sha"] and r["state"] in ("APPROVED", "CHANGES_REQUESTED", "DISMISSED"):
                verdicts[r["user"]["login"]] = r["state"]
        others = [state for login, state in verdicts.items() if login != author]
        return "APPROVED" in others and "CHANGES_REQUESTED" not in verdicts.values()

    # ---- reading it back ----

    def report(self, projects: list[str]) -> list[dict[str, Any]]:
        now = self.clock()
        return [
            {"workstream": name, "last_24_hours": summary(self.path, workstream=name, now=now),
             "since_last_verified": failure_streak(self.path, workstream=name, now=now),
             "escalate": needs_escalation(self.path, workstream=name, now=now)}
            for name in [*projects, *(w["workstream"] for w in self.watches)]
        ]
