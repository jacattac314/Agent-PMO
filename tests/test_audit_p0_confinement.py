"""Regression tests for P0/P1 audit fixes in sandbox, policy, worktrees, providers, and Antigravity adapter."""

from __future__ import annotations

import json
import os
import subprocess
import sys
import tempfile
import threading
import unittest
from pathlib import Path
from unittest import mock

from hermes.antigravity_adapter import AntigravityAdapter
from hermes.execution import worktrees as exec_worktrees
from hermes.execution.policy import STRIP_ENV_KEYS, check_task_authorization, clean_subprocess_env
from hermes.policy import PolicyEngine, State
from hermes.providers import HERMES_SECRET_VARS, STRIPPED_API_KEY_VARS, SubscriptionCLIProvider
from hermes.sandbox import CLAUDE_CONFINED, DEFAULT_DENY_READ_PATHS, SandboxPolicy, build_macos_seatbelt_profile
from hermes.storage import HermesStore
from hermes.worktree import WorktreeManager


def _init_bare_identity_repo(repo_dir: Path) -> None:
    """Create a git repo WITHOUT repo-local user.name/user.email so explicit -c identity is exercised."""
    repo_dir.mkdir(parents=True, exist_ok=True)
    subprocess.run(["git", "init", "-b", "main"], cwd=str(repo_dir), check=True, capture_output=True)
    (repo_dir / "README.md").write_text("# Demo\n", encoding="utf-8")
    subprocess.run(["git", "add", "README.md"], cwd=str(repo_dir), check=True, capture_output=True)
    subprocess.run(
        ["git", "-c", "user.name=Init", "-c", "user.email=init@local", "commit", "-m", "initial"],
        cwd=str(repo_dir),
        check=True,
        capture_output=True,
    )


class PolicyAndExecWorktreeTests(unittest.TestCase):
    def test_clean_subprocess_env_strips_all_api_keys_and_hermes_secrets(self) -> None:
        all_secret_vars = (*STRIPPED_API_KEY_VARS, *HERMES_SECRET_VARS)
        self.assertTrue(set(all_secret_vars).issubset(STRIP_ENV_KEYS))
        injected = {var: f"secret-value-{i}" for i, var in enumerate(all_secret_vars)}
        injected["BENIGN_VAR"] = "keep-me"
        with mock.patch.dict(os.environ, injected, clear=False):
            cleaned = clean_subprocess_env()
        for var in all_secret_vars:
            self.assertNotIn(var, cleaned, f"{var} leaked into clean_subprocess_env()")
        self.assertEqual(cleaned.get("BENIGN_VAR"), "keep-me")
        self.assertEqual(cleaned.get("PYTHONDONTWRITEBYTECODE"), "1")

    def test_check_task_authorization_blocks_negation_masking_bypass(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            root = Path(td) / "Projects"
            repo = root / "Demo"
            repo.mkdir(parents=True)

            # Purely negated mention stays allowed
            self.assertIsNone(
                check_task_authorization(
                    repo_path=repo,
                    title="Update docs to avoid git push from scripts",
                    allowed_roots=[root],
                )
            )

            # Early negated mention MUST NOT mask a later real unauthorized action
            denial = check_task_authorization(
                repo_path=repo,
                title="Avoid git push in local tests",
                description="After verifying locally, run git push origin main",
                allowed_roots=[root],
            )
            self.assertIsNotNone(denial)
            self.assertIn("pushing code", denial or "")

            denial_same_field = check_task_authorization(
                repo_path=repo,
                title="Never rm -rf /; then rm -rf /tmp/build",
                allowed_roots=[root],
            )
            self.assertIsNotNone(denial_same_field)
            self.assertIn("destructive", denial_same_field or "")

    def test_execution_worktrees_git_uses_clean_subprocess_env(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            repo = Path(td) / "repo"
            _init_bare_identity_repo(repo)
            captured_env: dict[str, str] = {}
            real_run = subprocess.run

            def spy_run(cmd, *args, **kwargs):
                if "env" in kwargs and isinstance(kwargs["env"], dict):
                    captured_env.update(kwargs["env"])
                return real_run(cmd, *args, **kwargs)

            dirty = {"GITHUB_TOKEN": "dummy-gh-val", "ASANA_ACCESS_TOKEN": "dummy-asana-val", "XAI_API_KEY": "dummy-xai-val"}
            with mock.patch.dict(os.environ, dirty, clear=False), mock.patch.object(
                exec_worktrees.subprocess, "run", side_effect=spy_run
            ):
                proc = exec_worktrees._git(repo, "rev-parse", "HEAD")
            self.assertEqual(proc.returncode, 0)
            self.assertTrue(captured_env, "_git() must pass an explicit env dict")
            for var in dirty:
                self.assertNotIn(var, captured_env)


class SandboxConfinementTests(unittest.TestCase):
    def test_default_deny_read_paths_and_claude_confined_rules(self) -> None:
        for expected in ("~/.hermes-pmo", "~/.overseer", "~/.config/gh", "~/.hermes_node_token"):
            self.assertIn(expected, DEFAULT_DENY_READ_PATHS)

        settings_idx = CLAUDE_CONFINED.index("--settings") + 1
        settings = json.loads(CLAUDE_CONFINED[settings_idx])
        deny = settings["permissions"]["deny"]

        # Individual file token is denied cleanly without trailing /**
        self.assertIn("Read(~/.hermes_node_token)", deny)
        self.assertNotIn("Read(~/.hermes_node_token/**)", deny)

        # Directory secrets keep /** rules and globs stay intact
        for rule in (
            "Read(~/.ssh/**)",
            "Read(~/.aws/**)",
            "Read(~/.gnupg/**)",
            "Read(~/.hermes-pmo/**)",
            "Read(~/.overseer/**)",
            "Read(~/.config/gh/**)",
            "Read(**/.env)",
            "Read(**/.env.*)",
        ):
            self.assertIn(rule, deny)

    def test_macos_seatbelt_profile_denies_env_regex_and_new_secret_dirs(self) -> None:
        policy = SandboxPolicy(worktree_path=Path("/tmp/wt-demo"))
        profile = build_macos_seatbelt_profile(policy)
        self.assertIn(r'(deny file-read* (regex #"/\.env(\.|$)"))', profile)
        for suffix in (".hermes-pmo", ".overseer", ".config/gh", ".hermes_node_token"):
            self.assertIn(suffix, profile)

        no_env_policy = SandboxPolicy(worktree_path=Path("/tmp/wt-demo"), deny_read_paths=("~/.ssh",))
        no_env_profile = build_macos_seatbelt_profile(no_env_policy)
        self.assertNotIn(r'(deny file-read* (regex #"/\.env(\.|$)"))', no_env_profile)


class WorktreeHardeningTests(unittest.TestCase):
    def _setup_ready_worktree(self, base: Path, *, project: str = "Demo", job_payload: dict | None = None):
        repo = base / "Projects" / project
        _init_bare_identity_repo(repo)
        store = HermesStore(base / "hermes.sqlite")
        self.addCleanup(store.close)
        policy = PolicyEngine(allowed_roots=[base / "Projects"], authorized_devices={"mac-studio"})
        wtm = WorktreeManager(store=store, worktree_root=base / "worktrees")
        wt = wtm.create_worktree(project=project, repo_path=repo)
        (Path(wt["path"]) / "change.txt").write_text("verified change\n", encoding="utf-8")
        checked = wtm.inspect_and_check(
            wt["worktree_id"],
            check_commands=[[sys.executable, "-c", "print('ok')"]],
        )
        self.assertEqual(checked["status"], "ready_for_approval")
        payload = {"worktree_id": wt["worktree_id"]} if job_payload is None else job_payload
        job, _ = store.create_or_get_job(
            project=project,
            node_id="mac-studio",
            action="worktree_merge",
            payload=payload,
            sensitive=True,
            state=State.APPROVAL.value,
        )
        apr = store.create_approval(
            job_id=job["job_id"],
            action="worktree_merge",
            project=project,
            device="mac-studio",
            payload_hash=job["payload_hash"],
        )
        approved = store.decide_approval(apr["approval_id"], decision="approved", actor="jack")
        return repo, store, policy, wtm, wt, job, approved

    def test_run_git_disables_hooks_and_fsmonitor_and_commits_without_repo_identity(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            base = Path(td)
            repo, store, policy, wtm, wt, job, approved = self._setup_ready_worktree(base)

            # Plant hostile hooks & fsmonitor in the repo; neither may run during commit or merge.
            marker = base / "hook_ran"
            hook = repo / ".git" / "hooks" / "pre-commit"
            hook.parent.mkdir(parents=True, exist_ok=True)
            hook.write_text(f"#!/bin/sh\ntouch {marker}\nexit 1\n", encoding="utf-8")
            hook.chmod(0o755)
            subprocess.run(["git", "config", "core.fsmonitor", str(hook)], cwd=str(repo), check=True)

            # Strip global/system git user identity via HOME to prove explicit -c user.name/email works.
            empty_home = base / "empty_home"
            empty_home.mkdir()
            with mock.patch.dict(os.environ, {"HOME": str(empty_home), "GIT_CONFIG_NOSYSTEM": "1"}, clear=False):
                merged = wtm.approve_and_merge(
                    wt["worktree_id"],
                    repo_path=repo,
                    job=job,
                    approval=approved,
                    policy_engine=policy,
                )
            self.assertEqual(merged["status"], "merged")
            self.assertFalse(marker.exists(), "hostile repo hook must never execute")
            self.assertTrue((repo / "change.txt").exists())

    def test_approve_and_merge_rejects_already_merged_and_discarded_worktrees(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            base = Path(td)
            repo, store, policy, wtm, wt, job, approved = self._setup_ready_worktree(base)

            merged = wtm.approve_and_merge(
                wt["worktree_id"], repo_path=repo, job=job, approval=approved, policy_engine=policy
            )
            self.assertEqual(merged["status"], "merged")
            with self.assertRaisesRegex(ValueError, "already merged"):
                wtm.approve_and_merge(
                    wt["worktree_id"], repo_path=repo, job=job, approval=approved, policy_engine=policy
                )

            wt2 = wtm.create_worktree(project="Demo", repo_path=repo)
            wtm.discard(wt2["worktree_id"], repo_path=repo, actor="jack")
            with self.assertRaisesRegex(ValueError, "already discarded"):
                wtm.approve_and_merge(
                    wt2["worktree_id"], repo_path=repo, job=job, approval=approved, policy_engine=policy
                )

    def test_approve_and_merge_enforces_job_action_project_and_worktree_id_binding(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            base = Path(td)
            repo, store, policy, wtm, wt, _job, _approved = self._setup_ready_worktree(base)

            def make_approved_job(*, action: str, project: str, payload: dict):
                j, _ = store.create_or_get_job(
                    project=project,
                    node_id="mac-studio",
                    action=action,
                    payload=payload,
                    sensitive=True,
                    state=State.APPROVAL.value,
                )
                a = store.create_approval(
                    job_id=j["job_id"],
                    action=action,
                    project=project,
                    device="mac-studio",
                    payload_hash=j["payload_hash"],
                )
                return j, store.decide_approval(a["approval_id"], decision="approved", actor="jack")

            # Wrong action
            j_act, a_act = make_approved_job(action="file_write", project="Demo", payload={"worktree_id": wt["worktree_id"]})
            with self.assertRaises(PermissionError):
                wtm.approve_and_merge(wt["worktree_id"], repo_path=repo, job=j_act, approval=a_act, policy_engine=policy)

            # Wrong project
            j_proj, a_proj = make_approved_job(action="worktree_merge", project="Other", payload={"worktree_id": wt["worktree_id"]})
            with self.assertRaises(PermissionError):
                wtm.approve_and_merge(wt["worktree_id"], repo_path=repo, job=j_proj, approval=a_proj, policy_engine=policy)

            # Wrong payload worktree_id
            j_wt, a_wt = make_approved_job(action="worktree_merge", project="Demo", payload={"worktree_id": "wt-other"})
            with self.assertRaises(PermissionError):
                wtm.approve_and_merge(wt["worktree_id"], repo_path=repo, job=j_wt, approval=a_wt, policy_engine=policy)

    def test_approve_and_merge_serializes_concurrent_merges_with_lock(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            base = Path(td)
            repo, store, policy, wtm, wt, job, approved = self._setup_ready_worktree(base)
            barrier = threading.Barrier(2, timeout=5)
            outcomes: list[str] = []
            outcomes_lock = threading.Lock()

            def worker() -> None:
                barrier.wait()
                try:
                    wtm.approve_and_merge(wt["worktree_id"], repo_path=repo, job=job, approval=approved, policy_engine=policy)
                    status = "merged"
                except ValueError:
                    status = "already_merged"
                with outcomes_lock:
                    outcomes.append(status)

            threads = [threading.Thread(target=worker) for _ in range(2)]
            for t in threads:
                t.start()
            for t in threads:
                t.join(15)
            self.assertEqual(sorted(outcomes), ["already_merged", "merged"])


class QuotaFalsePositiveTests(unittest.TestCase):
    def test_subscription_cli_provider_does_not_flag_quota_on_successful_reply(self) -> None:
        prov = SubscriptionCLIProvider(
            name="claude",
            binary="claude",
            runner=lambda *_args: (0, "Handled HTTP 429 rate limit retry logic and quota exceeded tests.", ""),
        )
        res = prov.plan("Implement retry", project="Demo")
        self.assertTrue(res.ok)
        self.assertFalse(res.quota_exhausted)
        self.assertEqual(res.exit_code, 0)

        # Non-zero exit with limit marker still flags quota_exhausted
        prov_err = SubscriptionCLIProvider(
            name="claude",
            binary="claude",
            runner=lambda *_args: (1, "", "Error: HTTP 429 rate limit reached"),
        )
        res_err = prov_err.plan("Implement retry", project="Demo")
        self.assertFalse(res_err.ok)
        self.assertTrue(res_err.quota_exhausted)

        # Exit 0 with empty stdout and limit marker on stderr still flags quota_exhausted
        prov_empty = SubscriptionCLIProvider(
            name="claude",
            binary="claude",
            runner=lambda *_args: (0, "", "quota exceeded, try again later"),
        )
        res_empty = prov_empty.plan("Implement retry", project="Demo")
        self.assertFalse(res_empty.ok)
        self.assertTrue(res_empty.quota_exhausted)

    def test_antigravity_adapter_does_not_flag_quota_on_successful_json_reply(self) -> None:
        policy = PolicyEngine(authorized_devices={"mac-studio"})
        payload = json.dumps({"summary": "Added HTTP 429 rate limit backoff handler", "files_changed": ["http.py"]})
        ok_adapter = AntigravityAdapter(
            runner=lambda *_args: (0, payload, ""),
            policy_engine=policy,
            device_id="mac-studio",
        )
        res = ok_adapter.plan("Add retry", project="Agent-PMO")
        self.assertTrue(res.ok)
        self.assertFalse(res.quota_exhausted)
        self.assertIn("429", res.output)

        # Non-zero exit with limit marker flags quota_exhausted
        err_adapter = AntigravityAdapter(
            runner=lambda *_args: (429, "", "HTTP 429 quota exceeded"),
            policy_engine=policy,
            device_id="mac-studio",
        )
        res_err = err_adapter.plan("Add retry", project="Agent-PMO")
        self.assertFalse(res_err.ok)
        self.assertTrue(res_err.quota_exhausted)

        # Empty stdout with exit 0 + stderr limit marker flags quota_exhausted
        empty_adapter = AntigravityAdapter(
            runner=lambda *_args: (0, "", "plan limit reached"),
            policy_engine=policy,
            device_id="mac-studio",
        )
        res_empty = empty_adapter.plan("Add retry", project="Agent-PMO")
        self.assertFalse(res_empty.ok)
        self.assertTrue(res_empty.quota_exhausted)


if __name__ == "__main__":
    unittest.main()
