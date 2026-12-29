"""Developer-first zero-dependency `hermes` CLI (`run`, `verify`, `status`)."""

from __future__ import annotations

import argparse
from typing import Sequence

from hermes.cli.benchmark_cmd import run_benchmark_command
from hermes.cli.lineage_cmd import run_lineage_command
from hermes.cli.run_cmd import run_task_command
from hermes.cli.status_cmd import run_status_command
from hermes.cli.verify_cmd import run_verify_command


def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        prog="hermes",
        description="Hermes — Verifiable Execution & Approval Layer for AI Coding Agents.",
    )
    sub = parser.add_subparsers(dest="command", required=True)

    run_p = sub.add_parser("run", help="Run an agent in an isolated worktree, verify against original tests, and approve merge.")
    run_p.add_argument("task", help="Task prompt or objective description")
    run_p.add_argument("--repo", default=".", help="Target git repository path (default: current directory)")
    run_p.add_argument("--agent", default="", help="Coding agent adapter (claude, codex, gemini)")
    run_p.add_argument("--exec", dest="exec_cmd", default="", help="Explicit command to run inside the isolated worktree")
    run_p.add_argument("--check", action="append", required=True, help="Verification command (repeatable, e.g. 'pytest')")
    run_p.add_argument("--sandbox", choices=("off", "best_effort", "strict"), default=None)
    run_p.add_argument("--approve", choices=("prompt", "yes", "no"), default="prompt")
    run_p.add_argument("--timeout", type=int, default=300)
    run_p.add_argument("--ledger", default=None, help="Optional JSONL ledger path to record run outcomes")
    run_p.add_argument("--ontology", default=None, help="Optional JSONL operational ontology graph path")
    run_p.add_argument("--keep-worktree", action="store_true", help="Keep unmerged worktree on disk for inspection")
    run_p.add_argument("--json", dest="as_json", action="store_true")

    ver_p = sub.add_parser("verify", help="Verify a git checkout against original unmodified tests and offline secret scan.")
    ver_p.add_argument("--repo", default=".", help="Target git repository path")
    ver_p.add_argument("--base", default="HEAD", help="Base git ref containing original tests (default: HEAD)")
    ver_p.add_argument("--check", action="append", required=True, help="Verification command (repeatable)")
    ver_p.add_argument("--sandbox", choices=("off", "best_effort", "strict"), default=None)
    ver_p.add_argument("--timeout", type=int, default=120)
    ver_p.add_argument("--no-secret-scan", action="store_true")
    ver_p.add_argument("--json", dest="as_json", action="store_true")

    lin_p = sub.add_parser("lineage", help="Inspect operational ontology objects and Task -> Commit lineage graphs.")
    lin_p.add_argument("target_id", nargs="?", default=None, help="Optional object ID (e.g. task:run-1234abcd)")
    lin_p.add_argument("--ontology", default=".hermes/ontology.jsonl", help="Ontology JSONL file path")
    lin_p.add_argument("--json", dest="as_json", action="store_true")

    bench_p = sub.add_parser("benchmark", help="Score a preregistered paired benchmark offline.")
    bench_p.add_argument("--db", required=True, help="Existing trusted controller SQLite ledger")
    bench_p.add_argument("--manifest", required=True, help="Operator-owned paired case JSON")
    bench_p.add_argument("--manifest-sha256", required=True, help="Preregistered SHA-256 of the manifest")
    bench_p.add_argument("--inspect-arm", choices=("baseline", "candidate"),
                         help="Emit Inspect AI precomputed_scores JSON for one arm")

    st_p = sub.add_parser("status", help="Show sandbox runtime availability, installed agent CLIs, and repo state.")
    st_p.add_argument("--repo", default=".")
    st_p.add_argument("--ledger", default=None)
    st_p.add_argument("--json", dest="as_json", action="store_true")

    return parser


def main(argv: Sequence[str] | None = None) -> int:
    parser = build_parser()
    args = parser.parse_args(list(argv) if argv is not None else None)
    if args.command == "verify":
        return run_verify_command(
            repo=args.repo,
            base=args.base,
            checks=args.check,
            sandbox_mode=args.sandbox,
            timeout=args.timeout,
            no_secret_scan=args.no_secret_scan,
            as_json=args.as_json,
        )
    if args.command == "run":
        return run_task_command(
            task=args.task,
            repo=args.repo,
            checks=args.check,
            agent=args.agent,
            exec_cmd=args.exec_cmd,
            sandbox_mode=args.sandbox,
            approve_mode=args.approve,
            timeout=args.timeout,
            ledger_file=args.ledger,
            ontology_file=args.ontology,
            keep_worktree=args.keep_worktree,
            as_json=args.as_json,
        )
    if args.command == "benchmark":
        return run_benchmark_command(args.db, args.manifest, args.manifest_sha256, args.inspect_arm)
    if args.command == "lineage":
        return run_lineage_command(target_id=args.target_id, ontology_file=args.ontology, as_json=args.as_json)
    return run_status_command(repo=args.repo, ledger_file=args.ledger, as_json=args.as_json)
