"""Host-owned execution control; worker narratives are never completion evidence.

The host supplies policy, registered tool dispatch and independent observation.
This module deliberately exposes no shell, network credentials or model tool.
The journal stores execution claims, not the canonical hourly run ledger.
"""
from dataclasses import dataclass
import hashlib
import json
import sqlite3
import time
from typing import Callable

from assurance.gate import validate


@dataclass(frozen=True)
class Action:
    tool: str
    project: str
    device: str
    argv: tuple[str, ...]

    def __post_init__(self):
        if (not all(isinstance(x, str) and x.strip() for x in
                    (self.tool, self.project, self.device))
                or not isinstance(self.argv, tuple)
                or not all(isinstance(x, str) and "\x00" not in x for x in self.argv)):
            raise ValueError("invalid exact action")

    def key(self):
        raw = json.dumps([self.tool, self.project, self.device, self.argv],
                         separators=(",", ":"))
        return hashlib.sha256(raw.encode()).hexdigest()


@dataclass(frozen=True)
class Receipt:
    """From the trusted tool adapter, never from a worker's narrative."""
    action_key: str
    receipt_id: str
    executed: bool
    no_effect: bool = False


@dataclass(frozen=True)
class Observation:
    """From a separate trusted readback adapter bound to the receipt."""
    receipt_id: str
    evidence: dict
    retry_safe: bool = False


class ExecutionJournal:
    """Atomic one-run claim in the host-owned SQLite database.

    An interrupted claim is deliberately not replayed automatically: the
    operator/host must reconcile possible side effects before another run.
    """
    def __init__(self, path, *, clock=time.time, lease_seconds=300):
        if type(lease_seconds) is not int or not 1 <= lease_seconds <= 3600:
            raise ValueError("bounded execution lease required")
        self.path = path
        self.clock = clock
        self.lease_seconds = lease_seconds
        with sqlite3.connect(path) as db:
            db.execute("""CREATE TABLE IF NOT EXISTS execution_claims(
                run_id TEXT PRIMARY KEY, plan_key TEXT NOT NULL,
                outcome TEXT NOT NULL)""")
            db.execute("""CREATE TABLE IF NOT EXISTS execution_scope_holds(
                project TEXT PRIMARY KEY, run_id TEXT NOT NULL,
                expires REAL NOT NULL)""")

    def claim(self, run_id, plan_key, project):
        with sqlite3.connect(self.path) as db:
            db.execute("BEGIN IMMEDIATE")
            row = db.execute("SELECT plan_key,outcome FROM execution_claims WHERE run_id=?",
                             (run_id,)).fetchone()
            hold = db.execute("SELECT run_id,expires FROM execution_scope_holds WHERE project=?",
                              (project,)).fetchone()
            if row:
                if row[0] != plan_key:
                    raise ValueError("run id already bound to another plan")
                prior = json.loads(row[1])
                if prior["status"] == "in_progress" and hold and self.clock() >= hold[1]:
                    prior = {"status": "escalation_required", "attempts": [],
                             "reason": "stale execution claim; reconcile before retry"}
                    db.execute("UPDATE execution_claims SET outcome=? WHERE run_id=?",
                               (json.dumps(prior, sort_keys=True), run_id))
                    return False, prior | {"new_escalation": True}
                return False, prior
            if hold:
                blocking = db.execute("SELECT outcome FROM execution_claims WHERE run_id=?",
                                      (hold[0],)).fetchone()
                if (blocking and json.loads(blocking[0])["status"] == "in_progress"
                        and self.clock() >= hold[1]):
                    prior = {"status": "escalation_required", "attempts": [],
                             "reason": "stale execution claim; reconcile before retry"}
                    db.execute("UPDATE execution_claims SET outcome=? WHERE run_id=?",
                               (json.dumps(prior, sort_keys=True), hold[0]))
                    return False, prior | {"new_escalation": True, "blocking_run": hold[0]}
                return False, {"status": "blocked", "attempts": [],
                               "reason": "prior project execution requires reconciliation",
                               "blocking_run": hold[0]}
            db.execute("INSERT INTO execution_claims VALUES (?, ?, ?)",
                       (run_id, plan_key, '{"status":"in_progress","attempts":[]}'))
            db.execute("INSERT INTO execution_scope_holds VALUES (?, ?, ?)",
                       (project, run_id, self.clock() + self.lease_seconds))
            return True, {"status": "in_progress", "attempts": []}

    def active(self, run_id, project):
        with sqlite3.connect(self.path) as db:
            row = db.execute("SELECT expires FROM execution_scope_holds WHERE project=? AND run_id=?",
                             (project, run_id)).fetchone()
            return bool(row and self.clock() < row[0])

    def finish(self, run_id, outcome, *, release):
        with sqlite3.connect(self.path) as db:
            cursor = db.execute(
                "UPDATE execution_claims SET outcome=? WHERE run_id=? AND outcome=?",
                (json.dumps(outcome, sort_keys=True), run_id,
                 '{"status":"in_progress","attempts":[]}'))
            if cursor.rowcount != 1:
                raise RuntimeError("execution claim missing or already finalized")
            if release:
                db.execute("DELETE FROM execution_scope_holds WHERE run_id=?", (run_id,))

    def record_notification(self, run_id, delivered):
        with sqlite3.connect(self.path) as db:
            db.execute("BEGIN IMMEDIATE")
            row = db.execute("SELECT outcome FROM execution_claims WHERE run_id=?",
                             (run_id,)).fetchone()
            result = json.loads(row[0])
            result["notification_delivered"] = delivered
            db.execute("UPDATE execution_claims SET outcome=? WHERE run_id=?",
                       (json.dumps(result, sort_keys=True), run_id))
            return result

    def reconcile(self, project, run_id, verify_resolution):
        """Host-only recovery: trusted verifier must confirm no outstanding
        effects before releasing a terminal hold. Never replays an action."""
        if verify_resolution(project, run_id) is not True:
            return False
        with sqlite3.connect(self.path) as db:
            db.execute("BEGIN IMMEDIATE")
            row = db.execute("SELECT outcome FROM execution_claims WHERE run_id=?",
                             (run_id,)).fetchone()
            if not row or json.loads(row[0])["status"] == "in_progress":
                return False
            return db.execute("DELETE FROM execution_scope_holds WHERE project=? AND run_id=?",
                              (project, run_id)).rowcount == 1


class ExecutionController:
    """Deterministically dispatch at most two distinct authorized actions.

    All callbacks are trusted host dependencies, never supplied by the agent.
    The policy must revalidate exact action/project/device/expiry immediately
    before dispatch; the adapter must enforce its own timeout and policy.
    A timeout/exception or ambiguous effect cannot authorize a retry.
    """
    def __init__(self, journal: ExecutionJournal, authorize: Callable,
                 tools: dict[str, Callable], observe: Callable,
                 escalate: Callable):
        self.journal = journal
        self.authorize = authorize
        self.tools = dict(tools)
        self.observe = observe
        self.escalate = escalate

    def _notify(self, run_id, reason):
        try:
            delivered = self.escalate(run_id, reason) is True
        except Exception:
            delivered = False
        return self.journal.record_notification(run_id, delivered)

    def run(self, run_id: str, actions: tuple[Action, ...], previous_sha: str):
        if not isinstance(run_id, str) or not run_id.strip():
            raise ValueError("run id required")
        if not 1 <= len(actions) <= 2 or not all(isinstance(a, Action) for a in actions):
            raise ValueError("one or two exact actions required")
        if len({a.project for a in actions}) != 1:
            raise ValueError("attempts must target one project")
        keys = [a.key() for a in actions]
        if len(set(keys)) != len(keys):
            raise ValueError("retry must be materially distinct")
        if (not isinstance(previous_sha, str) or len(previous_sha) != 40
                or any(c not in "0123456789abcdef" for c in previous_sha)):
            raise ValueError("verified baseline sha required")
        plan_key = hashlib.sha256(json.dumps([previous_sha, keys]).encode()).hexdigest()
        claimed, prior = self.journal.claim(run_id, plan_key, actions[0].project)
        if not claimed:
            # May be another active process or a crashed dispatch. Never replay.
            if prior.get("new_escalation"):
                return self._notify(prior.get("blocking_run", run_id), prior["reason"])
            return prior
        attempts = []
        unresolved = False
        reason = "attempt budget exhausted"
        for action in actions:
            key = action.key()
            entry = {"action_key": key, "dispatched": False}
            attempts.append(entry)
            dispatch = self.tools.get(action.tool)
            if dispatch is None:
                reason = "unregistered tool"
                entry["failure"] = reason
                break
            try:
                allowed = self.authorize(action) is True
            except Exception:
                allowed = False
            if not allowed:
                reason = "authorization denied or unavailable"
                entry["failure"] = reason
                break
            if not self.journal.active(run_id, action.project):
                reason = "execution lease expired; reconcile before retry"
                entry["failure"] = reason
                unresolved = True
                break
            try:
                entry["dispatched"] = True
                unresolved = True
                receipt = dispatch(action)
            except Exception:
                reason = "dispatch outcome unknown; reconcile before retry"
                entry["failure"] = reason
                break
            if (not isinstance(receipt, Receipt) or receipt.action_key != key
                    or not isinstance(receipt.receipt_id, str) or not receipt.receipt_id.strip()
                    or type(receipt.executed) is not bool or type(receipt.no_effect) is not bool
                    or (receipt.executed and receipt.no_effect)):
                reason = "invalid dispatch receipt; reconcile before retry"
                entry["failure"] = reason
                break
            # Keep raw commands, output, credentials and errors out of journal.
            entry["receipt_hash"] = hashlib.sha256(receipt.receipt_id.encode()).hexdigest()
            if not receipt.executed:
                reason = "adapter reports no execution"
                entry["failure"] = reason
                if receipt.no_effect:
                    unresolved = False
                    continue
                break
            try:
                observation = self.observe(action, receipt)
                if (not isinstance(observation, Observation)
                        or observation.receipt_id != receipt.receipt_id
                        or not isinstance(observation.evidence, dict)):
                    raise ValueError("unbound observation")
                failures = validate(observation.evidence, previous_sha)
                test = observation.evidence
                if (test.get("diff_base_sha") != previous_sha
                        or test.get("diff_head_sha") != test.get("sha")
                        or test.get("descends_from_baseline") is not True
                        or test.get("commit_author_verified") is not True):
                    failures.append("exact baseline-to-head diff and commit authorship not verified")
                if (test.get("test_sha") != test.get("sha")
                        or not isinstance(test.get("test_command"), str)
                        or not test["test_command"].strip()
                        or type(test.get("tests_passed")) is not int
                        or test["tests_passed"] <= 0
                        or type(test.get("tests_failed")) is not int
                        or test["tests_failed"] != 0):
                    failures.append("executed regression tests not verified for exact commit")
            except Exception:
                reason = "independent evidence unavailable; reconcile before retry"
                entry["failure"] = reason
                break
            if not failures:
                result = {"status": "verified", "attempts": attempts,
                          "sha": observation.evidence["sha"]}
                self.journal.finish(run_id, result, release=True)
                return result
            entry["gate_failures"] = failures
            reason = "evidence gate rejected result"
            # Independent readback must affirm safe recovery; missing review or
            # pending CI alone is not a reason to dispatch a duplicate change.
            if observation.retry_safe is not True:
                break
            unresolved = False
        result = {"status": "escalation_required", "attempts": attempts, "reason": reason}
        self.journal.finish(run_id, result, release=not unresolved)
        return self._notify(run_id, reason)
