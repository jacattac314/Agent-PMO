"""Regression tests for P0/P1 CI, frontend, manifest integrity, traversal, and repo hygiene fixes."""

from __future__ import annotations

import importlib.util
import os
import re
import shutil
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path
from unittest import mock

from hermes import verification
from hermes.aeil import AEILGate, AEILStageResult, verify_manifest, write_manifest
from hermes.contract import parse_contract
from hermes.dag_planner import build_repo_import_graph, extract_mentioned_files, plan_conflict_free_waves
from hermes.secret_scan import scan_directory_builtin
from hermes.storage import HermesStore

REPO_ROOT = Path(__file__).resolve().parent.parent


def _load_hygiene_module():
    spec = importlib.util.spec_from_file_location("check_repo_hygiene", REPO_ROOT / "scripts" / "check_repo_hygiene.py")
    assert spec is not None and spec.loader is not None
    mod = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(mod)
    return mod


class FrontendHardeningTests(unittest.TestCase):
    def test_mission_control_preview_iframe_sandbox_and_url_allowlist(self) -> None:
        html = (REPO_ROOT / "hermes" / "static" / "mission_control" / "home.html").read_text(encoding="utf-8")
        # Must never combine allow-scripts with allow-same-origin on untrusted preview iframes.
        self.assertNotIn("allow-same-origin", html)
        self.assertIn('sandbox="allow-scripts"', html)
        self.assertIn("function safePreviewUrl(url)", html)
        # Verify safePreviewUrl is applied for both initial render and dynamic updates.
        self.assertIn("const safeUrl = safePreviewUrl(prop.preview_url);", html)
        self.assertIn('src="${esc(safeUrl)}"', html)
        self.assertIn("if (iframe) iframe.src = safeUrl;", html)

        # Execute the extracted safePreviewUrl function in Node.js if available.
        node = shutil.which("node")
        if node:
            match = re.search(r"function safePreviewUrl\(url\)\s*\{.*?\n    \}", html, re.DOTALL)
            self.assertIsNotNone(match, "Could not locate safePreviewUrl definition")
            assert match is not None
            js_test = (
                match.group(0)
                + "\n"
                + """
const assert = require("assert");
assert.strictEqual(safePreviewUrl("/preview/abc/index.html"), "/preview/abc/index.html");
assert.strictEqual(safePreviewUrl("  /preview/demo  "), "/preview/demo");
assert.strictEqual(safePreviewUrl("https://example.com/app"), "https://example.com/app");
for (const bad of [
  "javascript:alert(1)",
  "JAVASCRIPT:alert(1)",
  "data:text/html,<script>alert(1)</script>",
  "http://example.com/app",
  "//evil.com/preview/index.html",
  "/other/path",
  "/preview/bad\\nline",
  "",
  null,
  undefined,
  123,
]) {
  assert.strictEqual(safePreviewUrl(bad), "", "Expected rejection for: " + String(bad));
}
console.log("OK");
"""
            )
            proc = subprocess.run([node, "-e", js_test], capture_output=True, text=True, check=False)
            self.assertEqual(proc.returncode, 0, proc.stderr)
            self.assertEqual(proc.stdout.strip(), "OK")

    def test_index_html_chunked_audio_base64_handles_large_buffers(self) -> None:
        html = (REPO_ROOT / "hermes" / "static" / "index.html").read_text(encoding="utf-8")
        self.assertNotIn("String.fromCharCode(...new Uint8Array(buf))", html)
        self.assertIn("bytes.subarray(i, i + chunkSize)", html)
        # Preserve XSS hygiene invariants.
        self.assertNotIn("innerHTML", html)
        self.assertNotIn("outerHTML", html)
        self.assertNotIn("document.write", html)

        node = shutil.which("node")
        if node:
            js_test = """
const assert = require("assert");
const size = 200000;
const bytes = new Uint8Array(size);
for (let i = 0; i < size; i++) bytes[i] = i & 0xff;
const chunkSize = 8192;
let binary = "";
for (let i = 0; i < bytes.length; i += chunkSize) {
  binary += String.fromCharCode(...bytes.subarray(i, i + chunkSize));
}
const b64 = btoa(binary);
assert.strictEqual(b64, Buffer.from(bytes).toString("base64"));
console.log("OK");
"""
            proc = subprocess.run([node, "-e", js_test], capture_output=True, text=True, check=False)
            self.assertEqual(proc.returncode, 0, proc.stderr)
            self.assertEqual(proc.stdout.strip(), "OK")


class ManifestRootHashIntegrityTests(unittest.TestCase):
    def test_verify_manifest_rejects_rewritten_manifest_root_hash(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            ev_dir = Path(td)
            (ev_dir / "checks.json").write_text('{"passed": true}\n', encoding="utf-8")
            _, root_sha = write_manifest(ev_dir, ["checks.json"])

            # Valid root hash passes.
            self.assertEqual(verify_manifest(ev_dir, expected_manifest_sha256=root_sha), 1)

            # Attacker tampers with both checks.json AND rewrites manifest.sha256 to match.
            (ev_dir / "checks.json").write_text('{"passed": false}\n', encoding="utf-8")
            _, forged_sha = write_manifest(ev_dir, ["checks.json"])
            self.assertNotEqual(root_sha, forged_sha)

            # Without root hash check, rewritten manifest matches forged file; WITH expected root hash, it MUST fail!
            with self.assertRaisesRegex(ValueError, "Manifest root hash mismatch"):
                verify_manifest(ev_dir, expected_manifest_sha256=root_sha)

    def test_aeil_gate_catches_forged_manifest_rewrite(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            base = Path(td)
            store = HermesStore(base / "aeil.sqlite")
            ev_root = base / "evidence"
            try:
                gate = AEILGate(
                    store=store,
                    evidence_root=ev_root,
                    implement_fn=lambda i, fb: AEILStageResult(True, "impl", commit_sha="a" * 40, artifacts={"patch.txt": "ok\n"}),
                    test_fn=lambda i, r: AEILStageResult(True, "tests", exit_code=0, output="ok", artifacts={"tests.txt": "ok\n"}),
                    audit_fn=lambda i, r, t: AEILStageResult(True, "audit", output="ok", artifacts={"audit.txt": "ok\n"}),
                    implementer_agent="codex",
                    auditor_agent="claude",
                )
                res = gate.run(job_key="root-hash-job", project="Agent-PMO")
                self.assertEqual(res["status"], "verified")

                # Forge both evidence artifact AND manifest.sha256.
                ev_dir = ev_root / res["attempt_id"]
                (ev_dir / "tests.txt").write_text("FORGED\n", encoding="utf-8")
                write_manifest(ev_dir, ["patch.txt", "tests.txt", "audit.txt", "summary.json"])

                res2 = gate.run(job_key="root-hash-job", project="Agent-PMO")
                self.assertEqual(res2["status"], "integrity_failed")
                self.assertIn("Manifest root hash mismatch", res2["error"])
            finally:
                store.close()

    def test_verification_clearance_checks_manifest_root_hash(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            base = Path(td)
            repo = base / "repo"
            repo.mkdir()
            verification.git_out(repo, "init", "-b", "main")
            verification.git_out(repo, "config", "user.name", "t")
            verification.git_out(repo, "config", "user.email", "t@t")
            (repo / "README.md").write_text("hi\n", encoding="utf-8")
            verification.git_out(repo, "add", "-A")
            verification.git_out(repo, "commit", "-m", "init")
            base_sha = verification.git_out(repo, "rev-parse", "HEAD")

            (repo / "calc.py").write_text("x = 1\n", encoding="utf-8")
            verification.git_out(repo, "add", "-A")
            verification.git_out(repo, "commit", "-m", "add calc")
            head_sha = verification.git_out(repo, "rev-parse", "HEAD")

            notes = (
                "Objective: Add calc\n"
                "Acceptance criteria:\n- AC1 [check:suite] works\n"
                "Expected evidence: tests\n"
                "Depends on: none\n"
                "Allowed paths: calc.py\n"
                "Minimum tests: 1\n"
                "Value: 10\n"
                "Risk: reversible\n"
                "Approved by: operator\n"
                "Deadline: 2026-12-30\n"
            )
            contract = parse_contract(notes, {"suite": {"argv": ["true"]}})

            ev_dir = base / "ev"
            ev_dir.mkdir()
            (ev_dir / "checks.json").write_text('{"suite": {"passed": true}}\n', encoding="utf-8")
            _, root_sha = write_manifest(ev_dir, ["checks.json"])

            evidence = {
                "commit_sha": head_sha,
                "base_sha": base_sha,
                "contract_hash": "chash",
                "checks": {"suite": {"passed": True, "exit_code": 0}},
                "tests_run": 1,
                "review": {"approved": True, "reviewed_sha": head_sha},
                "reviewer": "judge",
                "agent": "builder",
                "manifest_sha256": root_sha,
            }
            self.assertEqual(
                verification.clearance(evidence, repo=repo, contract=contract, contract_hash="chash", evidence_dir=ev_dir),
                [],
            )

            # Forge both checks.json and manifest.sha256 -> clearance MUST reject via manifest_sha256 root hash!
            (ev_dir / "checks.json").write_text('{"suite": {"passed": false}}\n', encoding="utf-8")
            write_manifest(ev_dir, ["checks.json"])
            missing = verification.clearance(evidence, repo=repo, contract=contract, contract_hash="chash", evidence_dir=ev_dir)
            self.assertTrue(missing)
            self.assertTrue(any("Manifest root hash mismatch" in item for item in missing), missing)


class PrunedWalkAndDotfileTests(unittest.TestCase):
    def test_secret_scan_prunes_skipped_dirs_without_descending(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            root = Path(td)
            (root / "clean.py").write_text("VALUE = 1\n", encoding="utf-8")
            fake_tok = "ghp_" + "A1b2C3d4E5f6G7h8I9j0"
            for skipped in (".git", "node_modules", ".venv"):
                nested = root / skipped / "deep"
                nested.mkdir(parents=True)
                (nested / "leak.txt").write_text(f"token={fake_tok}\n", encoding="utf-8")

            visited_dirs: list[str] = []
            real_walk = os.walk

            def spy_walk(top, *args, **kwargs):
                for dirpath, dirnames, filenames in real_walk(top, *args, **kwargs):
                    visited_dirs.append(Path(dirpath).resolve().as_posix())
                    yield dirpath, dirnames, filenames

            with mock.patch("hermes.secret_scan.os.walk", side_effect=spy_walk):
                res = scan_directory_builtin(root)

            self.assertTrue(res["passed"])
            self.assertEqual(res["files_scanned"], 1)
            for skipped in (".git", "node_modules", ".venv"):
                self.assertFalse(
                    any(f"/{skipped}" in d for d in visited_dirs),
                    f"os.walk descended into skipped dir {skipped}: {visited_dirs}",
                )

    def test_dag_planner_prunes_skipped_dirs_and_preserves_dotfiles(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            root = Path(td)
            (root / "shared.py").write_text("X = 1\n", encoding="utf-8")
            (root / "app.py").write_text("import shared\n", encoding="utf-8")
            for skipped in (".git", "node_modules", ".venv"):
                nested = root / skipped / "pkg"
                nested.mkdir(parents=True)
                (nested / "ignored.py").write_text("import shared\n", encoding="utf-8")

            visited_dirs: list[str] = []
            real_walk = os.walk

            def spy_walk(top, *args, **kwargs):
                for dirpath, dirnames, filenames in real_walk(top, *args, **kwargs):
                    visited_dirs.append(Path(dirpath).resolve().as_posix())
                    yield dirpath, dirnames, filenames

            with mock.patch("hermes.dag_planner.os.walk", side_effect=spy_walk):
                graph = build_repo_import_graph(root)

            self.assertEqual(graph, {"app.py": {"shared.py"}})
            for skipped in (".git", "node_modules", ".venv"):
                self.assertFalse(
                    any(f"/{skipped}" in d for d in visited_dirs),
                    f"dag_planner descended into skipped dir {skipped}: {visited_dirs}",
                )

        # Dotfile path normalization preserves leading dot and rejects parent traversal.
        mentioned = extract_mentioned_files(
            "Update .github/workflows/ci.yml and ./.github/workflows/controller-tests.yml and ././app.py not ../escape.py"
        )
        self.assertEqual(
            mentioned,
            [".github/workflows/ci.yml", ".github/workflows/controller-tests.yml", "app.py"],
        )

        plan = plan_conflict_free_waves(
            [
                {"id": "t1", "title": "Harden .github/workflows/ci.yml", "target_files": ["./.github/workflows/ci.yml"]},
                {"id": "t2", "title": "Add timeouts", "target_files": [".github/workflows/ci.yml"]},
                {"id": "t3", "title": "Independent", "target_files": [".github/workflows/controller-tests.yml"]},
            ]
        )
        t1 = next(t for t in plan["tasks"] if t["id"] == "t1")
        t2 = next(t for t in plan["tasks"] if t["id"] == "t2")
        t3 = next(t for t in plan["tasks"] if t["id"] == "t3")
        self.assertEqual(t1["target_files"], [".github/workflows/ci.yml"])
        self.assertEqual(t2["target_files"], [".github/workflows/ci.yml"])
        self.assertEqual(t3["target_files"], [".github/workflows/controller-tests.yml"])
        # t1 and t2 share `.github/workflows/ci.yml` so they are serialized; t3 runs in wave 1 with t1.
        self.assertEqual(plan["waves"], [["t1", "t3"], ["t2"]])


class WorkflowAndRepoHygieneTests(unittest.TestCase):
    def test_github_workflows_permissions_branches_and_timeouts(self) -> None:
        ctrl = (REPO_ROOT / ".github" / "workflows" / "controller-tests.yml").read_text(encoding="utf-8")
        self.assertRegex(ctrl, r"(?m)^permissions:\s*\n\s+contents:\s*read\b")
        push_block = re.search(r"push:\s*\n\s+branches:\s*\[([^\]]+)\]", ctrl)
        self.assertIsNotNone(push_block)
        assert push_block is not None
        self.assertIn("main", push_block.group(1))

        ci = (REPO_ROOT / ".github" / "workflows" / "ci.yml").read_text(encoding="utf-8")
        # Extract each top-level job block under `jobs:` and verify it declares timeout-minutes.
        jobs_section = ci.split("\njobs:\n", 1)[1]
        job_blocks = re.split(r"(?m)^  ([a-z0-9-]+):\s*$", jobs_section)
        # job_blocks alternates [preamble, job_name, job_body, ...]
        job_names = job_blocks[1::2]
        job_bodies = job_blocks[2::2]
        self.assertGreaterEqual(len(job_names), 5)
        for name, body in zip(job_names, job_bodies):
            m = re.search(r"(?m)^    timeout-minutes:\s*(\d+)\s*$", body)
            self.assertIsNotNone(m, f"Job {name!r} in ci.yml is missing timeout-minutes")
            assert m is not None
            self.assertGreater(int(m.group(1)), 0)
            self.assertLessEqual(int(m.group(1)), 15)

    def test_repo_hygiene_forbidden_files_and_expanded_extensions(self) -> None:
        hygiene = _load_hygiene_module()
        with tempfile.TemporaryDirectory() as td:
            root = Path(td)
            forbidden_paths = [
                root / "private.json",
                root / "config" / "private.json",
                root / ".hermes_node_token",
                root / "state" / ".hermes_node_token",
                root / "hermes.sqlite",
                root / "data" / "hermes.sqlite3",
                root / "data" / "hermes.sqlite-wal",
            ]
            for p in forbidden_paths:
                p.parent.mkdir(parents=True, exist_ok=True)
                p.write_text("x\n", encoding="utf-8")

            errs = hygiene.check_hygiene(forbidden_paths, root=root)
            self.assertEqual(len(errs), len(forbidden_paths), errs)

            # Allowed filenames must not be flagged as forbidden.
            allowed = [root / ".env.example", root / "hermes" / "sqlite_store.py"]
            for p in allowed:
                p.parent.mkdir(parents=True, exist_ok=True)
                p.write_text("ok = True\n", encoding="utf-8")
            self.assertEqual(hygiene.check_hygiene(allowed, root=root), [])

            # Expanded code extensions must catch real Tailscale hostnames and CGNAT IPs.
            fake_ts_host = ".".join(("prod-box", "tail99999", "ts", "net"))
            fake_cgnat_ip = ".".join(("100", "64", "1", "2"))
            for ext in (".py", ".js", ".html", ".swift", ".sh", ".rego", ".toml"):
                sample = root / f"leak{ext}"
                sample.write_text(f"host = {fake_ts_host}\nip = {fake_cgnat_ip}\n", encoding="utf-8")
                ext_errs = hygiene.check_hygiene([sample], root=root)
                self.assertEqual(len(ext_errs), 2, f"Expected 2 errors for {ext}, got {ext_errs}")

        # Running the hygiene script against the real repository must exit 0 cleanly.
        proc = subprocess.run(
            [sys.executable, str(REPO_ROOT / "scripts" / "check_repo_hygiene.py")],
            cwd=REPO_ROOT,
            capture_output=True,
            text=True,
            check=False,
        )
        self.assertEqual(proc.returncode, 0, proc.stderr or proc.stdout)


if __name__ == "__main__":
    unittest.main()
