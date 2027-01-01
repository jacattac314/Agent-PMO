"""TDD tests for `.hermes.toml` repo configuration, security guardrails, `hermes init`, and GitHub Action."""

from __future__ import annotations

import io
import json
import subprocess
import sys
import tempfile
import unittest
from contextlib import redirect_stderr, redirect_stdout
from pathlib import Path

from hermes.cli import main as hermes_main
from hermes.kernel.config import _parse_toml_fallback, detect_repo_checks, load_repo_config


def _run_cli(argv: list[str]) -> tuple[int, str, str]:
    out, err = io.StringIO(), io.StringIO()
    with redirect_stdout(out), redirect_stderr(err):
        code = hermes_main(argv)
    return code, out.getvalue(), err.getvalue()


def _init_git_repo(repo: Path) -> None:
    repo.mkdir(parents=True, exist_ok=True)
    (repo / "calc.py").write_text("def add(a: int, b: int) -> int:\n    return a - b\n", encoding="utf-8")
    (repo / "tests").mkdir(exist_ok=True)
    (repo / "tests" / "__init__.py").write_text("", encoding="utf-8")
    (repo / "tests" / "test_calc.py").write_text(
        "import unittest\nfrom calc import add\n"
        "class T(unittest.TestCase):\n"
        "    def test_add(self): self.assertEqual(add(2, 3), 5)\n",
        encoding="utf-8",
    )
    for args in (["init", "-q", "-b", "main"], ["add", "."], ["commit", "-qm", "init"]):
        subprocess.run(
            ["git", "-c", "user.name=Test", "-c", "user.email=test@example.com", *args],
            cwd=repo,
            check=True,
            capture_output=True,
        )


class RepoConfigAndInitTests(unittest.TestCase):
    def setUp(self) -> None:
        self._tmp = tempfile.TemporaryDirectory(prefix="hermes-cfg-test-")
        self.addCleanup(self._tmp.cleanup)
        self.tmp = Path(self._tmp.name)
        self.repo = self.tmp / "app"
        _init_git_repo(self.repo)

    def test_init_scaffolds_config_gitignores_state_and_enables_zero_flag_run_verify_lineage(self) -> None:
        code, out, _ = _run_cli(["init", "--repo", str(self.repo), "--agent", "codex", "--json"])
        self.assertEqual(code, 0, out)
        init_data = json.loads(out)
        self.assertTrue(init_data["ok"])
        self.assertEqual(init_data["agent"], "codex")
        self.assertTrue(init_data["gitignore_updated"])
        self.assertIn(".hermes/", (self.repo / ".gitignore").read_text(encoding="utf-8"))

        # Second init without --force must fail cleanly.
        code2, _, _ = _run_cli(["init", "--repo", str(self.repo), "--json"])
        self.assertEqual(code2, 1)

        # Commit .hermes.toml and .gitignore so base repo is clean.
        for args in (["add", ".hermes.toml", ".gitignore"], ["commit", "-qm", "add hermes config"]):
            subprocess.run(
                ["git", "-c", "user.name=Test", "-c", "user.email=test@example.com", *args],
                cwd=self.repo,
                check=True,
                capture_output=True,
            )

        # Run WITHOUT --check, --ledger, or --ontology — all come from .hermes.toml!
        fix = self.tmp / "fix.py"
        fix.write_text("from pathlib import Path\nPath('calc.py').write_text('def add(a, b):\\n    return a + b\\n')\n", encoding="utf-8")
        r_code, r_out, _ = _run_cli(
            [
                "run",
                "Fix add via .hermes.toml",
                "--repo",
                str(self.repo),
                "--exec",
                f"{sys.executable} {fix}",
                "--sandbox",
                "off",
                "--approve",
                "yes",
                "--json",
            ]
        )
        self.assertEqual(r_code, 0, r_out)
        run_data = json.loads(r_out)
        self.assertEqual(run_data["status"], "merged")
        self.assertTrue(run_data["merged"])

        # Verify WITHOUT --check works via .hermes.toml.
        v_code, v_out, _ = _run_cli(["verify", "--repo", str(self.repo), "--sandbox", "off", "--json"])
        self.assertEqual(v_code, 0, v_out)
        self.assertTrue(json.loads(v_out)["passed"])

        # Lineage WITHOUT --ontology discovers .hermes/ontology.jsonl from .hermes.toml.
        l_code, l_out, _ = _run_cli(["lineage", f"task:{run_data['task_id']}", "--repo", str(self.repo), "--json"])
        self.assertEqual(l_code, 0, l_out)
        graph = json.loads(l_out)
        self.assertEqual(len(graph["objects"]), 7)

        # Status WITHOUT --ledger discovers .hermes/runs.jsonl from .hermes.toml.
        s_code, s_out, _ = _run_cli(["status", "--repo", str(self.repo), "--json"])
        self.assertEqual(s_code, 0, s_out)
        st = json.loads(s_out)
        self.assertEqual(len(st["recent_runs"]), 1)
        self.assertTrue(st["config"]["path"].endswith(".hermes.toml"))

    def test_security_guardrails_reject_unsafe_repo_config_values(self) -> None:
        bad_configs = [
            ('[hermes]\nchecks = ["pytest"]\napprove = "yes"\n', "approve"),
            ('[hermes]\nchecks = ["pytest"]\nsandbox = "off"\n', "sandbox"),
            ('[hermes]\nchecks = ["pytest"]\nexec = "rm -rf /"\n', "Forbidden key"),
            ('[hermes]\nchecks = ["pytest"]\nledger = "../escape.jsonl"\n', "escapes"),
            ('[hermes]\nchecks = ["pytest"]\nontology = "/tmp/outside.jsonl"\n', "relative path"),
            ('[hermes]\nchecks = ["pytest"]\ntimeout = 99999\n', "timeout"),
            ('[hermes]\nchecks = ["pytest"]\nbase = "--upload-pack=pwn"\n', "base"),
        ]
        for content, expected in bad_configs:
            (self.repo / ".hermes.toml").write_text(content, encoding="utf-8")
            with self.assertRaises(ValueError, msg=f"Should reject: {content}") as ctx:
                load_repo_config(self.repo)
            self.assertIn(expected.lower(), str(ctx.exception).lower())

    def test_fallback_toml_parser_handles_comments_sections_arrays_and_ints(self) -> None:
        raw = (
            "# top comment\n"
            "[hermes]\n"
            'agent = "claude" # inline comment\n'
            'checks = [\n'
            '  "python3 -m unittest discover -s tests", # check 1\n'
            '  "ruff check .",\n'
            ']\n'
            "timeout = 180\n"
            'sandbox = "strict"\n'
        )
        parsed = _parse_toml_fallback(raw)
        self.assertEqual(parsed["hermes"]["agent"], "claude")
        self.assertEqual(parsed["hermes"]["timeout"], 180)
        self.assertEqual(parsed["hermes"]["checks"], ["python3 -m unittest discover -s tests", "ruff check ."])

    def test_detect_repo_checks_handles_multiple_ecosystems(self) -> None:
        eco = self.tmp / "polyglot"
        eco.mkdir()
        (eco / "pytest.ini").write_text("[pytest]\n", encoding="utf-8")
        (eco / "go.mod").write_text("module example.com/m\n", encoding="utf-8")
        (eco / "Cargo.toml").write_text("[package]\nname = 'm'\n", encoding="utf-8")
        (eco / "package.json").write_text(json.dumps({"scripts": {"test": "vitest run"}}), encoding="utf-8")
        detected = detect_repo_checks(eco)
        self.assertEqual(detected, ["python3 -m pytest", "npm test", "go test ./...", "cargo test"])

    def test_github_action_avoids_direct_input_shell_interpolation(self) -> None:
        root = Path(__file__).resolve().parents[1]
        action_text = (root / ".github" / "actions" / "hermes-verify" / "action.yml").read_text(encoding="utf-8")
        wf_text = (root / ".github" / "workflows" / "hermes-verify.yml").read_text(encoding="utf-8")
        run_block = action_text.split("run: |", 1)[1]
        self.assertNotIn("${{ inputs.", run_block)
        self.assertIn("python3 -I -", run_block)
        self.assertIn("permissions:", wf_text)
        self.assertIn("contents: read", wf_text)
        self.assertIn("timeout-minutes:", wf_text)

    def test_audit_hardening_rejects_symlinks_git_paths_forbidden_flags_and_sibling_keys(self) -> None:
        # 1. Symlinked .hermes.toml rejected by load_repo_config and hermes init
        outside = self.tmp / "outside.toml"
        outside.write_text('[hermes]\nchecks = ["pytest"]\n', encoding="utf-8")
        (self.repo / ".hermes.toml").symlink_to(outside)
        with self.assertRaises(ValueError):
            load_repo_config(self.repo)
        c_sym, _, _ = _run_cli(["init", "--repo", str(self.repo), "--force", "--json"])
        self.assertEqual(c_sym, 1)
        (self.repo / ".hermes.toml").unlink()

        # 2. Symlinked .gitignore rejected by hermes init
        gi_target = self.tmp / "gi_target"
        gi_target.write_text("", encoding="utf-8")
        (self.repo / ".gitignore").symlink_to(gi_target)
        c_gi, _, _ = _run_cli(["init", "--repo", str(self.repo), "--json"])
        self.assertEqual(c_gi, 1)
        (self.repo / ".gitignore").unlink()
        if (self.repo / ".hermes.toml").exists():
            (self.repo / ".hermes.toml").unlink()

        # 3. Confined paths, sibling sections, non-string types, forbidden flags, unclosed quotes
        bad_configs = [
            ('[hermes]\nchecks = ["pytest"]\nledger = ".git/hooks/post-checkout"\n', ".git"),
            ('[hermes]\nchecks = ["pytest"]\nledger = "runs.jsonl"\n', ".hermes/"),
            ('[hermes]\nchecks = ["pytest"]\nledger = 123\n', "string"),
            ('rogue = 1\n[hermes]\nchecks = ["pytest"]\n', "unexpected top-level"),
            ('[hermes]\nchecks = ["claude --dangerously-skip-permissions"]\n', "forbidden cli flag"),
            ('[hermes]\nchecks = ["cmd --no-sandbox=true"]\n', "forbidden cli flag"),
            ('[hermes]\nchecks = ["pytest \'unclosed"]\n', "invalid check command"),
        ]
        for content, expected in bad_configs:
            (self.repo / ".hermes.toml").write_text(content, encoding="utf-8")
            with self.assertRaises(ValueError, msg=f"Should reject: {content}") as ctx:
                load_repo_config(self.repo)
            self.assertIn(expected.lower(), str(ctx.exception).lower())

        # 4. Symlink inside .hermes/ rejected
        (self.repo / ".hermes").mkdir(exist_ok=True)
        (self.repo / ".hermes" / "runs.jsonl").symlink_to(outside)
        (self.repo / ".hermes.toml").write_text('[hermes]\nchecks = ["pytest"]\nledger = ".hermes/runs.jsonl"\n', encoding="utf-8")
        with self.assertRaises(ValueError) as ctx_s:
            load_repo_config(self.repo)
        self.assertIn("symlink", str(ctx_s.exception).lower())

        # 5. Parse errors never echo raw secret lines
        synthetic_secret = "sk-" + "ant-" + "SECRETVALUE1234567890"
        (self.repo / ".hermes.toml").write_text(f"bad = {synthetic_secret}\n", encoding="utf-8")
        with self.assertRaises(ValueError) as ctx_p:
            load_repo_config(self.repo)
        self.assertNotIn("SECRETVALUE", str(ctx_p.exception))

    def test_fallback_toml_parser_handles_escapes_raw_strings_hashes_and_rejects_duplicates(self) -> None:
        raw = (
            "[hermes] # section comment\n"
            r'checks = ["python3 -c \"print(1)#ok\"", '
            "'python3 -c \"print([1, 2])\"',]\n"
            'agent = "claude" # inline\n'
        )
        parsed = _parse_toml_fallback(raw)
        self.assertEqual(parsed["hermes"]["agent"], "claude")
        self.assertEqual(len(parsed["hermes"]["checks"]), 2)
        self.assertIn("#ok", parsed["hermes"]["checks"][0])
        self.assertIn("[1, 2]", parsed["hermes"]["checks"][1])

        with self.assertRaises(ValueError):
            _parse_toml_fallback('[hermes]\nagent = "claude"\nagent = "codex"\n')
        with self.assertRaises(ValueError):
            _parse_toml_fallback('[hermes]\nagent = "claude"\n[hermes]\ntimeout = 10\n')

    def test_verify_loads_trusted_config_from_base_ref_preventing_pr_tampering(self) -> None:
        (self.repo / ".hermes.toml").write_text(
            '[hermes]\nchecks = ["python3 -m unittest discover -s tests"]\nsandbox = "best_effort"\n',
            encoding="utf-8",
        )
        for args in (["add", ".hermes.toml"], ["commit", "-qm", "commit trusted config"]):
            subprocess.run(["git", "-c", "user.name=T", "-c", "user.email=t@t", *args], cwd=self.repo, check=True, capture_output=True)

        # Untrusted PR branch replaces .hermes.toml checks with a no-op while leaving calc.py broken!
        subprocess.run(["git", "checkout", "-qb", "pr-tamper"], cwd=self.repo, check=True, capture_output=True)
        (self.repo / ".hermes.toml").write_text('[hermes]\nchecks = ["python3 -c pass"]\n', encoding="utf-8")
        for args in (["add", ".hermes.toml"], ["commit", "-qm", "tamper config"]):
            subprocess.run(["git", "-c", "user.name=T", "-c", "user.email=t@t", *args], cwd=self.repo, check=True, capture_output=True)

        v_code, v_out, _ = _run_cli(["verify", "--repo", str(self.repo), "--base", "main", "--sandbox", "off", "--json"])
        self.assertEqual(v_code, 1, v_out)
        self.assertFalse(json.loads(v_out)["passed"])

    def test_verify_diff_secret_scan_ignores_preexisting_fixtures_and_catches_new_secrets(self) -> None:
        # Commit a pre-existing fake secret fixture on main (simulating redaction tests in a real repo).
        pre_secret = "ghp_" + "A" * 36
        (self.repo / "fixtures.py").write_text(f'FAKE_FIXTURE = "{pre_secret}"\n', encoding="utf-8")
        for args in (["add", "fixtures.py"], ["commit", "-qm", "add pre-existing fixture"]):
            subprocess.run(["git", "-c", "user.name=T", "-c", "user.email=t@t", *args], cwd=self.repo, check=True, capture_output=True)

        # Feature branch fixes calc.py cleanly without adding new secrets -> MUST PASS.
        subprocess.run(["git", "checkout", "-qb", "clean-fix"], cwd=self.repo, check=True, capture_output=True)
        (self.repo / "calc.py").write_text("def add(a: int, b: int) -> int:\n    return a + b\n", encoding="utf-8")
        for args in (["add", "calc.py"], ["commit", "-qm", "fix add"]):
            subprocess.run(["git", "-c", "user.name=T", "-c", "user.email=t@t", *args], cwd=self.repo, check=True, capture_output=True)

        c_ok, out_ok, _ = _run_cli(
            ["verify", "--repo", str(self.repo), "--base", "main", "--check", "python3 -m unittest discover -s tests", "--sandbox", "off", "--json"]
        )
        self.assertEqual(c_ok, 0, out_ok)
        rep_ok = json.loads(out_ok)
        self.assertTrue(rep_ok["passed"])
        self.assertEqual(rep_ok["secret_scan"]["finding_count"], 0)

        # Adding a NEW secret in the PR diff MUST BE REJECTED.
        new_secret = "ghp_" + "B" * 36
        (self.repo / "calc.py").write_text(f'TOKEN = "{new_secret}"\ndef add(a: int, b: int) -> int:\n    return a + b\n', encoding="utf-8")
        for args in (["add", "calc.py"], ["commit", "-qm", "leak secret"]):
            subprocess.run(["git", "-c", "user.name=T", "-c", "user.email=t@t", *args], cwd=self.repo, check=True, capture_output=True)

        c_bad, out_bad, _ = _run_cli(
            ["verify", "--repo", str(self.repo), "--base", "main", "--check", "python3 -m unittest discover -s tests", "--sandbox", "off", "--json"]
        )
        self.assertEqual(c_bad, 1, out_bad)
        rep_bad = json.loads(out_bad)
        self.assertFalse(rep_bad["passed"])
        self.assertGreaterEqual(rep_bad["secret_scan"]["finding_count"], 1)

    def test_packet_inherits_config_and_fails_on_missing_log_and_run_guards_detached_head(self) -> None:
        (self.repo / ".hermes.toml").write_text(
            '[hermes]\nchecks = ["python3 -m unittest discover -s tests"]\nledger = ".hermes/runs.jsonl"\nontology = ".hermes/ontology.jsonl"\n',
            encoding="utf-8",
        )
        for args in (["add", ".hermes.toml"], ["commit", "-qm", "cfg"]):
            subprocess.run(["git", "-c", "user.name=T", "-c", "user.email=t@t", *args], cwd=self.repo, check=True, capture_output=True)

        # Packet inherits checks from .hermes.toml
        p_ok, p_out, _ = _run_cli(["packet", "Fix calc", "--repo", str(self.repo), "--json"])
        self.assertEqual(p_ok, 0, p_out)
        self.assertIn("python3 -m unittest discover -s tests", json.loads(p_out)["markdown"])

        # Missing --failure-log exits 1 cleanly
        p_bad, _, _ = _run_cli(["packet", "Fix calc", "--repo", str(self.repo), "--failure-log", str(self.tmp / "nope.log"), "--json"])
        self.assertEqual(p_bad, 1)

        # Invalid timeout / malformed check / detached HEAD merge guard
        t_bad, t_out, _ = _run_cli(["run", "Fix", "--repo", str(self.repo), "--timeout", "0", "--json"])
        self.assertEqual(t_bad, 1)
        self.assertIn("timeout", json.loads(t_out)["error"].lower())

        q_bad, q_out, _ = _run_cli(["verify", "--repo", str(self.repo), "--check", "pytest 'unclosed", "--json"])
        self.assertEqual(q_bad, 1)
        self.assertIn("syntax", json.loads(q_out)["error"].lower())

        # Detached HEAD blocks merge cleanly and preserves verified branch
        head_sha = subprocess.run(["git", "rev-parse", "HEAD"], cwd=self.repo, check=True, capture_output=True, text=True).stdout.strip()
        subprocess.run(["git", "checkout", "-q", head_sha], cwd=self.repo, check=True, capture_output=True)
        fix = self.tmp / "fix_detached.py"
        fix.write_text("from pathlib import Path\nPath('calc.py').write_text('def add(a, b):\\n    return a + b\\n')\n", encoding="utf-8")
        r_code, r_out, _ = _run_cli(
            [
                "run",
                "Fix with token ghp_" + "C" * 36,
                "--repo",
                str(self.repo),
                "--exec",
                f"{sys.executable} {fix}",
                "--sandbox",
                "off",
                "--approve",
                "yes",
                "--json",
            ]
        )
        self.assertEqual(r_code, 1, r_out)
        data = json.loads(r_out)
        self.assertEqual(data["status"], "merge_blocked")
        self.assertTrue(data["branch_preserved"])
        self.assertIn("detached HEAD", data["error"])
        # Ontology & ledger files must redact the secret from the task title
        ont_raw = (self.repo / ".hermes" / "ontology.jsonl").read_text(encoding="utf-8")
        self.assertNotIn("ghp_" + "C" * 36, ont_raw)

    def test_diff_secret_scan_catches_non_ascii_and_quoted_filenames(self) -> None:
        from hermes.verify.secret_scan import _parse_diff_plus_header, scan_diff_for_secrets

        # Unit check for C-quoted Git header decoding (octal UTF-8 for 'clé.txt' and embedded quote).
        self.assertEqual(_parse_diff_plus_header('+++ "b/cl\\303\\251.txt"'), "clé.txt")
        self.assertEqual(_parse_diff_plus_header('+++ "b/has\\"quote.txt"'), 'has"quote.txt')
        self.assertEqual(_parse_diff_plus_header("+++ /dev/null"), "")

        base_sha = subprocess.run(["git", "rev-parse", "HEAD"], cwd=self.repo, check=True, capture_output=True, text=True).stdout.strip()
        subprocess.run(["git", "checkout", "-qb", "unicode-secret"], cwd=self.repo, check=True, capture_output=True)
        tok = "ghp_" + "U" * 36
        (self.repo / "clé.txt").write_text(f"TOKEN={tok}\n", encoding="utf-8")
        for args in (["add", "clé.txt"], ["commit", "-qm", "add unicode file with secret"]):
            subprocess.run(["git", "-c", "user.name=T", "-c", "user.email=t@t", *args], cwd=self.repo, check=True, capture_output=True)
        cand_sha = subprocess.run(["git", "rev-parse", "HEAD"], cwd=self.repo, check=True, capture_output=True, text=True).stdout.strip()

        res = scan_diff_for_secrets(self.repo, base_sha, cand_sha)
        self.assertFalse(res["passed"])
        self.assertEqual(res["files_scanned"], 1)
        self.assertEqual(res["finding_count"], 1)
        self.assertEqual(res["findings"][0]["file"], "clé.txt")

    def test_action_resolves_trusted_pr_base_or_fails_closed_when_base_omitted(self) -> None:
        root = Path(__file__).resolve().parents[1]
        action_text = (root / ".github" / "actions" / "hermes-verify" / "action.yml").read_text(encoding="utf-8")
        self.assertIn("HERMES_GITHUB_BASE_REF", action_text)
        self.assertIn("HERMES_GITHUB_EVENT_BEFORE", action_text)
        # Extract the embedded Python snippet from action.yml and run it without base -> must fail closed (exit 1).
        py_block = action_text.split("python3 -I - <<'PY'\n", 1)[1].rsplit("\n        PY", 1)[0]
        script = "\n".join(line[8:] if line.startswith("        ") else line for line in py_block.splitlines())
        env = {
            "PATH": "/usr/bin:/bin",
            "HERMES_ACTION_ROOT": str(root / ".github" / "actions" / "hermes-verify"),
            "HERMES_INPUT_REPO": str(self.repo),
            "HERMES_INPUT_BASE": "",
            "HERMES_GITHUB_BASE_REF": "",
            "HERMES_GITHUB_EVENT_BEFORE": "",
            "HERMES_INPUT_CHECKS": "python3 -m unittest discover -s tests",
            "HERMES_INPUT_SANDBOX": "off",
        }
        proc = subprocess.run([sys.executable, "-I", "-c", script], env=env, capture_output=True, text=True)
        self.assertEqual(proc.returncode, 1)
        self.assertIn("trusted comparison base", proc.stderr)

    def test_console_cli_builds_repo_hub_argv_validates_inputs_and_packaging_bundles_static_html(self) -> None:
        from unittest import mock
        from hermes.cli.console_cmd import build_console_hub_argv

        (self.repo / ".hermes.toml").write_text(
            '[hermes]\nchecks = ["python3 -m unittest discover -s tests"]\nledger = ".hermes/runs.jsonl"\nontology = ".hermes/ontology.jsonl"\n',
            encoding="utf-8",
        )
        argv = build_console_hub_argv(repo=str(self.repo), host="127.0.0.1", port=9876, allow_insecure_no_auth=True)
        self.assertIn("--repo", argv)
        self.assertIn(str(self.repo.resolve()), argv)
        self.assertIn("--port", argv)
        self.assertIn("9876", argv)
        self.assertIn("--allow-insecure-no-auth", argv)

        with self.assertRaises(ValueError):
            build_console_hub_argv(repo=str(self.repo), port=0)

        # Missing HERMES_ACCESS_TOKEN without --allow-insecure-no-auth fails closed with exit 2.
        with mock.patch.dict("os.environ", {"HERMES_ACCESS_TOKEN": ""}, clear=False):
            code, _, err = _run_cli(["console", "--repo", str(self.repo)])
        self.assertEqual(code, 2, err)
        self.assertIn("HERMES_ACCESS_TOKEN", err)

        # Packaging bundles hermes/static/*.html and root .hermes.toml parses cleanly.
        root = Path(__file__).resolve().parents[1]
        import hermes

        pyproj = (root / "pyproject.toml").read_text(encoding="utf-8")
        self.assertIn(f'version = "{hermes.__version__}"', pyproj)
        self.assertIn("static/*.html", pyproj)
        root_cfg = load_repo_config(root)
        self.assertTrue(root_cfg.checks)


if __name__ == "__main__":
    unittest.main()
