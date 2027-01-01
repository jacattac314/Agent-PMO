"""TDD tests for Hermes v2.4 Pillar 2 (Team Control Plane):
- Task 1: Multi-repo registry, idempotent run ingest & Agent Reliability Scorecard
- Task 2: Slack Block Kit approval cards, HMAC signature & single-use challenge callbacks
- Task 3: Hub Team APIs (/api/repos, /api/scorecard, /api/ingest/run, /api/integrations/slack/interactions),
          CLI `hermes scorecard`, and /ops Console Repo Switcher + Scorecard UI
"""

from __future__ import annotations

import json
import subprocess
import tempfile
import unittest
from pathlib import Path

from hermes.kernel.ontology import OntologyStore, record_run_lineage


def _git(repo: Path, *args: str) -> subprocess.CompletedProcess[str]:
    return subprocess.run(
        ["git", "-c", "user.name=Test", "-c", "user.email=test@example.com", *args],
        cwd=repo,
        check=True,
        capture_output=True,
        text=True,
    )


def _init_repo(base: Path, name: str) -> Path:
    repo = base / name
    repo.mkdir(parents=True)
    (repo / "app.py").write_text("def add(a, b):\n    return a - b\n", encoding="utf-8")
    (repo / "test_app.py").write_text(
        "import unittest\nfrom app import add\nclass T(unittest.TestCase):\n    def test_add(self): self.assertEqual(add(2, 3), 5)\n",
        encoding="utf-8",
    )
    (repo / ".gitignore").write_text(".hermes/\n", encoding="utf-8")
    _git(repo, "init", "-q", "-b", "main")
    _git(repo, "add", ".")
    _git(repo, "commit", "-qm", "init")
    return repo


class Task1RegistryIngestAndScorecardTests(unittest.TestCase):
    def setUp(self) -> None:
        self._tmp = tempfile.TemporaryDirectory(prefix="hermes-p2-t1-")
        self.addCleanup(self._tmp.cleanup)
        self.tmp = Path(self._tmp.name)

    def test_repo_registry_registers_validates_roots_and_resolves_local_repos(self) -> None:
        from hermes.control.registry import RepoRegistry

        allowed = self.tmp / "workspace"
        allowed.mkdir()
        outside = self.tmp / "outside"
        outside.mkdir()
        repo_a = _init_repo(allowed, "payments")
        repo_b = _init_repo(allowed, "auth-svc")
        rogue = _init_repo(outside, "rogue")

        reg = RepoRegistry(self.tmp / "state" / "repos.json", allowed_roots=[allowed])
        entry_a = reg.register_repo("payments", local_path=str(repo_a), default_branch="main")
        self.assertEqual(entry_a["name"], "payments")
        self.assertTrue(entry_a["is_local_git"])

        reg.register_repo("auth-svc", local_path=str(repo_b), remote_url="https://github.com/acme/auth-svc")
        self.assertEqual(reg.resolve_local_repo("payments"), repo_a.resolve())
        self.assertEqual({r["name"] for r in reg.list_repos()}, {"payments", "auth-svc"})

        # Outside allowed_roots MUST be rejected
        with self.assertRaises(ValueError):
            reg.register_repo("rogue", local_path=str(rogue))

        # Invalid repo name MUST be rejected
        with self.assertRaises(ValueError):
            reg.register_repo("../escape", local_path=str(repo_a))

    def test_ingest_run_telemetry_is_idempotent_redacts_secrets_and_feeds_scorecard(self) -> None:
        from hermes.control.registry import ingest_run_telemetry
        from hermes.control.scorecard import compute_reliability_scorecard

        led = self.tmp / ".hermes" / "runs.jsonl"
        ont = self.tmp / ".hermes" / "ontology.jsonl"
        aws_key = "AKIA" + "IOSFODNN7EXAMPLE"

        # 1. Claude first-pass verified + merged on payments
        r1 = ingest_run_telemetry(
            led,
            ont,
            {
                "task_id": "ci-001",
                "repo": "payments",
                "base_branch": "main",
                "agent": "claude",
                "status": "merged",
                "outcome": "verified",
                "attempts": 1,
                "commit_sha": "1" * 40,
                "verified_commit": "1" * 40,
                "branch": "hermes/exec-ci-001-a1",
                "secret_findings": 0,
            },
        )
        self.assertTrue(r1["ingested"])
        self.assertFalse(r1["duplicate"])

        # Duplicate replay of exact same event must be idempotent
        r1_dup = ingest_run_telemetry(
            led,
            ont,
            {
                "task_id": "ci-001",
                "repo": "payments",
                "base_branch": "main",
                "agent": "claude",
                "status": "merged",
                "outcome": "verified",
                "attempts": 1,
                "commit_sha": "1" * 40,
                "verified_commit": "1" * 40,
            },
        )
        self.assertTrue(r1_dup["duplicate"])

        # 2. Claude second-attempt verified_unmerged on payments
        ingest_run_telemetry(
            led,
            ont,
            {
                "task_id": "ci-002",
                "repo": "payments",
                "base_branch": "main",
                "agent": "claude",
                "status": "verified_unmerged",
                "outcome": "verified",
                "attempts": 2,
                "verified_commit": "2" * 40,
            },
        )

        # 3. Codex rejected by anti-cheat original tests on auth-svc
        ingest_run_telemetry(
            led,
            ont,
            {
                "task_id": "ci-003",
                "repo": "auth-svc",
                "base_branch": "main",
                "agent": "codex",
                "status": "rejected",
                "outcome": "failed",
                "attempts": 1,
                "problems": [f"check 'pytest' fails with the original tests; leaked {aws_key}"],
                "secret_findings": 0,
            },
        )

        # 4. Gemini rejected by secret scan on auth-svc
        ingest_run_telemetry(
            led,
            ont,
            {
                "task_id": "ci-004",
                "repo": "auth-svc",
                "base_branch": "main",
                "agent": "gemini",
                "status": "rejected",
                "outcome": "failed",
                "attempts": 1,
                "problems": ["pre-merge secret scan detected 1 potential secret(s)"],
                "secret_findings": 1,
            },
        )

        # Raw secret must NEVER land in ledger or ontology
        self.assertNotIn(aws_key, led.read_text(encoding="utf-8"))
        self.assertNotIn(aws_key, ont.read_text(encoding="utf-8"))

        # Overall scorecard across both repos
        sc = compute_reliability_scorecard(led, ont)
        self.assertEqual(sc["summary"]["total_tasks"], 4)
        self.assertEqual(sc["summary"]["verified_tasks"], 2)
        self.assertEqual(sc["summary"]["merged_tasks"], 1)
        self.assertEqual(sc["summary"]["rejected_tasks"], 2)
        self.assertEqual(sc["summary"]["anti_cheat_catches"], 1)
        self.assertEqual(sc["summary"]["secret_blocks"], 1)
        self.assertEqual(sc["summary"]["first_pass_rate_pct"], 25.0)
        self.assertEqual(sc["summary"]["verified_rate_pct"], 50.0)

        by_agent = {row["agent"]: row for row in sc["by_agent"]}
        self.assertEqual(by_agent["claude"]["total_tasks"], 2)
        self.assertEqual(by_agent["claude"]["first_pass_rate_pct"], 50.0)
        self.assertEqual(by_agent["claude"]["verified_rate_pct"], 100.0)
        self.assertEqual(by_agent["codex"]["anti_cheat_catches"], 1)
        self.assertEqual(by_agent["gemini"]["secret_blocks"], 1)

        # Repo-filtered scorecard
        sc_pay = compute_reliability_scorecard(led, ont, repo_filter="payments")
        self.assertEqual(sc_pay["summary"]["total_tasks"], 2)
        self.assertEqual(sc_pay["summary"]["verified_rate_pct"], 100.0)


class Task2SlackApprovalsTests(unittest.TestCase):
    def setUp(self) -> None:
        self._tmp = tempfile.TemporaryDirectory(prefix="hermes-p2-t2-")
        self.addCleanup(self._tmp.cleanup)
        self.tmp = Path(self._tmp.name)

    def test_slack_signature_challenge_replay_and_end_to_end_approve_merge(self) -> None:
        import hashlib
        import hmac
        import time
        from hermes.approvals.decision import DecisionError
        from hermes.approvals.slack import (
            build_slack_approval_card,
            handle_slack_interaction,
            verify_slack_signature,
        )

        secret = "slack-test-signing-secret-0123456789"
        now = int(time.time())
        body = "payload=%7B%22type%22%3A%22block_actions%22%7D"
        good_sig = "v0=" + hmac.new(secret.encode(), f"v0:{now}:{body}".encode(), hashlib.sha256).hexdigest()

        # 1. Valid signature passes; tampered body or stale timestamp fails closed
        self.assertTrue(verify_slack_signature(secret, str(now), body, good_sig, now=now))
        self.assertFalse(verify_slack_signature(secret, str(now), body + "x", good_sig, now=now))
        self.assertFalse(verify_slack_signature(secret, str(now - 600), body, good_sig, now=now))
        self.assertFalse(verify_slack_signature("", str(now), body, good_sig, now=now))

        # 2. Set up verified unmerged branch in a real git repo
        repo = _init_repo(self.tmp, "billing")
        base_sha = _git(repo, "rev-parse", "HEAD").stdout.strip()
        _git(repo, "checkout", "-q", "-b", "hermes/exec-slk-1-a1")
        (repo / "app.py").write_text("def add(a, b):\n    return a + b\n", encoding="utf-8")
        _git(repo, "commit", "-qam", "verified fix")
        v_sha = _git(repo, "rev-parse", "HEAD").stdout.strip()
        _git(repo, "checkout", "-q", "main")

        ont = repo / ".hermes" / "ontology.jsonl"
        led = repo / ".hermes" / "runs.jsonl"
        record_run_lineage(
            ont,
            repo_name="billing",
            base_branch="main",
            task_id="slk-1",
            task_title="Fix billing sum",
            wt_branch="hermes/exec-slk-1-a1",
            base_commit=base_sha,
            agent_name="claude",
            agent_exit=0,
            sandbox_backend="none",
            verdict_status="verified",
            secret_findings=0,
            problems=[],
            verified_commit=v_sha,
        )

        # 3. Build Slack Block Kit card with signed approve/discard buttons
        card = build_slack_approval_card(
            {
                "task_id": "slk-1",
                "title": "Fix billing sum",
                "repo": "billing",
                "base_branch": "main",
                "branch": "hermes/exec-slk-1-a1",
                "verified_commit": v_sha,
                "agent": "claude",
                "diff_stat": "app.py | 2 +-",
            },
            signing_secret=secret,
        )
        actions_block = [b for b in card["blocks"] if b.get("type") == "actions"][0]
        approve_token = actions_block["elements"][0]["value"]
        discard_token = actions_block["elements"][1]["value"]
        self.assertNotEqual(approve_token, discard_token)

        seen_nonces: set[str] = set()

        # 4. Agent/bot Slack user MUST be denied with 403 and NOT consume merge
        with self.assertRaises(DecisionError) as ctx_bot:
            handle_slack_interaction(
                {"user": {"username": "claude-bot"}, "actions": [{"action_id": "hermes_approve", "value": approve_token}]},
                signing_secret=secret,
                seen_nonces=seen_nonces,
                repo_path=repo,
                ontology_path=ont,
                ledger_path=led,
            )
        self.assertEqual(ctx_bot.exception.status_code, 403)

        # 5. Human Slack operator approves & merges cleanly
        res = handle_slack_interaction(
            {"user": {"username": "alice"}, "actions": [{"action_id": "hermes_approve", "value": approve_token}]},
            signing_secret=secret,
            seen_nonces=seen_nonces,
            repo_path=repo,
            ontology_path=ont,
            ledger_path=led,
        )
        self.assertTrue(res["result"]["ok"])
        self.assertEqual(res["result"]["status"], "merged")
        self.assertEqual(res["result"]["actor"], "alice")
        self.assertIn("a + b", (repo / "app.py").read_text(encoding="utf-8"))
        self.assertTrue(res["response"]["replace_original"])

        # 6. Replaying the same single-use challenge token MUST fail closed with 409
        with self.assertRaises(DecisionError) as ctx_replay:
            handle_slack_interaction(
                {"user": {"username": "alice"}, "actions": [{"action_id": "hermes_approve", "value": approve_token}]},
                signing_secret=secret,
                seen_nonces=seen_nonces,
                repo_path=repo,
                ontology_path=ont,
                ledger_path=led,
            )
        self.assertEqual(ctx_replay.exception.status_code, 409)


class Task3HubTeamApisCliAndUiTests(unittest.TestCase):
    def setUp(self) -> None:
        self._tmp = tempfile.TemporaryDirectory(prefix="hermes-p2-t3-")
        self.addCleanup(self._tmp.cleanup)
        self.tmp = Path(self._tmp.name)

    def test_cli_scorecard_command_emits_json_and_text(self) -> None:
        import io
        from contextlib import redirect_stdout
        from hermes.cli import main as hermes_main
        from hermes.control.registry import ingest_run_telemetry

        repo = _init_repo(self.tmp, "cli_sc")
        led = repo / ".hermes" / "runs.jsonl"
        ont = repo / ".hermes" / "ontology.jsonl"
        ingest_run_telemetry(led, ont, {"task_id": "t-1", "repo": "cli_sc", "agent": "claude", "status": "merged", "attempts": 1})
        ingest_run_telemetry(led, ont, {"task_id": "t-2", "repo": "cli_sc", "agent": "codex", "status": "rejected", "attempts": 1, "problems": ["fails with the original tests"]})

        buf = io.StringIO()
        with redirect_stdout(buf):
            code = hermes_main(["scorecard", "--repo", str(repo), "--ledger", str(led), "--ontology", str(ont), "--json"])
        self.assertEqual(code, 0)
        data = json.loads(buf.getvalue())
        self.assertEqual(data["summary"]["total_tasks"], 2)
        self.assertEqual(data["summary"]["anti_cheat_catches"], 1)

        txt = io.StringIO()
        with redirect_stdout(txt):
            code2 = hermes_main(["scorecard", "--repo", str(repo), "--ledger", str(led), "--ontology", str(ont)])
        self.assertEqual(code2, 0)
        self.assertIn("claude", txt.getvalue())
        self.assertIn("codex", txt.getvalue())

    def test_ops_html_includes_repo_switcher_and_scorecard_panel(self) -> None:
        root = Path(__file__).resolve().parents[1]
        html = (root / "hermes" / "static" / "ops.html").read_text(encoding="utf-8")
        self.assertIn('id="repo-filter"', html)
        self.assertIn('id="scorecard-panel"', html)
        self.assertIn("/api/repos", html)
        self.assertIn("/api/scorecard", html)

    def test_hub_team_apis_repos_ingest_scorecard_and_slack_callback(self) -> None:
        import asyncio
        import hashlib
        import hmac
        import os
        import time
        import urllib.parse

        from hermes.approvals.slack import build_slack_approval_card
        from hermes.hub import create_hub_app
        from hermes.storage import HermesStore

        ws = self.tmp / "ws"
        ws.mkdir()
        repo_a = _init_repo(ws, "alpha")
        repo_b = _init_repo(ws, "beta")
        base_b = _git(repo_b, "rev-parse", "HEAD").stdout.strip()
        _git(repo_b, "checkout", "-q", "-b", "hermes/exec-beta-1-a1")
        (repo_b / "app.py").write_text("def add(a, b):\n    return a + b\n", encoding="utf-8")
        _git(repo_b, "commit", "-qam", "fix beta")
        v_sha_b = _git(repo_b, "rev-parse", "HEAD").stdout.strip()
        _git(repo_b, "checkout", "-q", "main")

        state = self.tmp / "hub_state"
        state.mkdir()
        ont = state / "ontology.jsonl"
        led = state / "runs.jsonl"
        token = "hub-p2-test-token-99999"
        slack_secret = "slack-hub-secret-987654321"
        old_env = {k: os.environ.get(k) for k in ("HERMES_ACCESS_TOKEN", "HERMES_SLACK_SIGNING_SECRET")}
        os.environ["HERMES_ACCESS_TOKEN"] = token
        os.environ["HERMES_SLACK_SIGNING_SECRET"] = slack_secret
        try:
            store = HermesStore(state / "hub.sqlite")
            app = create_hub_app(
                store=store,
                allowed_roots=[ws],
                operator_token=token,
                heartbeat_scheduler_enabled=False,
                repo_path=repo_a,
                ontology_path=ont,
                ledger_path=led,
            )

            def asgi_call(method: str, target: str, body: bytes = b"", headers: dict[str, str] | None = None) -> tuple[int, dict]:
                path, _, qs = target.partition("?")
                hdr_list = [(k.lower().encode("latin-1"), v.encode("latin-1")) for k, v in (headers or {}).items()]
                scope = {
                    "type": "http", "asgi": {"version": "3.0"}, "http_version": "1.1",
                    "method": method, "scheme": "http", "path": path, "raw_path": path.encode("utf-8"),
                    "query_string": qs.encode("utf-8"), "headers": hdr_list,
                    "client": ("127.0.0.1", 50000), "server": ("127.0.0.1", 8765),
                }
                sent = False

                async def receive() -> dict:
                    nonlocal sent
                    if not sent:
                        sent = True
                        return {"type": "http.request", "body": body, "more_body": False}
                    return {"type": "http.disconnect"}

                status_code = 500
                chunks: list[bytes] = []

                async def send(msg: dict) -> None:
                    nonlocal status_code
                    if msg["type"] == "http.response.start":
                        status_code = int(msg["status"])
                    elif msg["type"] == "http.response.body":
                        chunks.append(msg.get("body", b""))

                asyncio.run(app(scope, receive, send))
                raw = b"".join(chunks).decode("utf-8", errors="replace")
                return status_code, json.loads(raw) if raw.strip().startswith("{") else {"raw": raw}

            def req_json(method: str, path: str, body: dict | None = None) -> tuple[int, dict]:
                raw = json.dumps(body).encode("utf-8") if body is not None else b""
                return asgi_call(method, path, raw, {"Authorization": f"Bearer {token}", "Content-Type": "application/json"})

            # 1. Register second repo `beta`
            st_reg, reg_res = req_json("POST", "/api/repos", {"name": "beta", "local_path": str(repo_b)})
            self.assertEqual(st_reg, 200, reg_res)
            st_ls, ls_res = req_json("GET", "/api/repos")
            self.assertEqual(st_ls, 200)
            self.assertTrue({"alpha", "beta"}.issubset({r["name"] for r in ls_res["repos"]}))

            # 2. Ingest verified_unmerged run on `beta`
            st_ing, ing_res = req_json(
                "POST",
                "/api/ingest/run",
                {
                    "task_id": "beta-1",
                    "repo": "beta",
                    "base_branch": "main",
                    "base_commit": base_b,
                    "branch": "hermes/exec-beta-1-a1",
                    "verified_commit": v_sha_b,
                    "agent": "claude",
                    "status": "verified_unmerged",
                    "outcome": "verified",
                    "attempts": 1,
                    "secret_findings": 0,
                },
            )
            self.assertEqual(st_ing, 200, ing_res)
            self.assertTrue(ing_res["ingested"])

            # 3. Scorecard reflects ingested run and supports ?repo=beta
            st_sc, sc_res = req_json("GET", "/api/scorecard?repo=beta")
            self.assertEqual(st_sc, 200, sc_res)
            self.assertEqual(sc_res["summary"]["total_tasks"], 1)
            self.assertEqual(sc_res["by_agent"][0]["agent"], "claude")

            # 4. Signed Slack callback approves & merges `beta-1` into `beta`'s main branch
            card = build_slack_approval_card(
                {"task_id": "beta-1", "repo": "beta", "base_branch": "main", "branch": "hermes/exec-beta-1-a1", "verified_commit": v_sha_b},
                signing_secret=slack_secret,
            )
            tok = [b for b in card["blocks"] if b["type"] == "actions"][0]["elements"][0]["value"]
            slack_payload = json.dumps({"user": {"username": "carol"}, "actions": [{"action_id": "hermes_approve", "value": tok}]})
            form_body = urllib.parse.urlencode({"payload": slack_payload})
            ts = str(int(time.time()))
            sig = "v0=" + hmac.new(slack_secret.encode(), f"v0:{ts}:{form_body}".encode(), hashlib.sha256).hexdigest()

            # Invalid signature must fail closed with 401
            bad_st, _ = asgi_call(
                "POST",
                "/api/integrations/slack/interactions",
                form_body.encode("utf-8"),
                {"Content-Type": "application/x-www-form-urlencoded", "X-Slack-Request-Timestamp": ts, "X-Slack-Signature": "v0=bad"},
            )
            self.assertEqual(bad_st, 401)

            ok_st, sbody = asgi_call(
                "POST",
                "/api/integrations/slack/interactions",
                form_body.encode("utf-8"),
                {"Content-Type": "application/x-www-form-urlencoded", "X-Slack-Request-Timestamp": ts, "X-Slack-Signature": sig},
            )
            self.assertEqual(ok_st, 200, sbody)
            self.assertTrue(sbody["replace_original"])
            self.assertIn("Approved & Merged", sbody["text"])
            self.assertIn("a + b", (repo_b / "app.py").read_text(encoding="utf-8"))
        finally:
            for k, v in old_env.items():
                if v is None:
                    os.environ.pop(k, None)
                else:
                    os.environ[k] = v


if __name__ == "__main__":
    unittest.main()
