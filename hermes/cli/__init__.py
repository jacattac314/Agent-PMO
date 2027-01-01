"""Developer-first zero-dependency `hermes` CLI (`init`, `run`, `list`, `approve`, `discard`, `verify`, `lineage`, `console`, `packet`, `status`)."""

from __future__ import annotations

import argparse
from typing import Sequence

from hermes.cli.console_cmd import run_console_command
from hermes.cli.decide_cmd import run_approve_command, run_discard_command, run_list_command
from hermes.cli.init_cmd import run_init_command
from hermes.cli.lineage_cmd import run_lineage_command
from hermes.cli.packet_cmd import run_packet_command
from hermes.cli.run_cmd import run_task_command
from hermes.cli.scorecard_cmd import run_scorecard_command
from hermes.cli.status_cmd import run_status_command
from hermes.cli.verify_cmd import run_verify_command
from hermes.kernel.packet import DEFAULT_MAX_PACKET_BYTES


def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        prog="hermes",
        description="Hermes — Verifiable Execution & Approval Layer for AI Coding Agents.",
    )
    sub = parser.add_subparsers(dest="command", required=True)

    init_p = sub.add_parser("init", help="Create .hermes.toml with detected checks and gitignore .hermes/ state.")
    init_p.add_argument("--repo", default=".", help="Target repository path (default: current directory)")
    init_p.add_argument("--agent", default="claude", choices=("claude", "codex", "gemini"))
    init_p.add_argument("--check", action="append", default=None, help="Explicit verification command(s) to save")
    init_p.add_argument("--sandbox", choices=("best_effort", "strict"), default="best_effort")
    init_p.add_argument("--force", action="store_true", help="Overwrite existing .hermes.toml")
    init_p.add_argument("--json", dest="as_json", action="store_true")

    run_p = sub.add_parser("run", help="Run an agent in an isolated worktree, verify against original tests, and approve merge.")
    run_p.add_argument("task", help="Task prompt or objective description")
    run_p.add_argument("--repo", default=".", help="Target git repository path (default: current directory)")
    run_p.add_argument("--agent", default="", help="Coding agent adapter (claude, codex, gemini; defaults to .hermes.toml)")
    run_p.add_argument("--exec", dest="exec_cmd", default="", help="Explicit command to run inside the isolated worktree")
    run_p.add_argument("--check", action="append", default=None, help="Verification command (repeatable; defaults to .hermes.toml)")
    run_p.add_argument("--sandbox", choices=("off", "best_effort", "strict"), default=None)
    run_p.add_argument("--approve", choices=("prompt", "yes", "no"), default=None)
    run_p.add_argument("--timeout", type=int, default=None)
    run_p.add_argument("--max-retries", type=int, default=0, help="Bounded retry count on normal check failures (0-3; never retries anti-cheat/secrets)")
    run_p.add_argument("--ledger", default=None, help="JSONL ledger path (defaults to .hermes.toml)")
    run_p.add_argument("--ontology", default=None, help="JSONL operational ontology path (defaults to .hermes.toml)")
    run_p.add_argument("--keep-worktree", action="store_true", help="Keep unmerged worktree on disk for inspection")
    run_p.add_argument("--json", dest="as_json", action="store_true")

    list_p = sub.add_parser("list", help="List Hermes runs and pending verified branches awaiting approval.")
    list_p.add_argument("--repo", default=".", help="Target git repository path")
    list_p.add_argument("--ledger", default=None, help="Explicit run ledger JSONL path")
    list_p.add_argument("--pending", action="store_true", help="Show only unmerged verified runs with live branches")
    list_p.add_argument("--limit", type=int, default=50)
    list_p.add_argument("--json", dest="as_json", action="store_true")

    app_p = sub.add_parser("approve", help="Approve and merge a deferred verified task branch into its pinned base branch.")
    app_p.add_argument("task_id", help="Task ID to approve and merge (e.g. run-1234abcd)")
    app_p.add_argument("--repo", default=".", help="Target git repository path")
    app_p.add_argument("--ledger", default=None, help="Explicit run ledger JSONL path")
    app_p.add_argument("--ontology", default=None, help="Explicit ontology JSONL path")
    app_p.add_argument("--actor", default="", help="Human operator name (defaults to $HERMES_OPERATOR or 'operator')")
    app_p.add_argument("--reason", default="", help="Optional audit rationale for approving")
    app_p.add_argument("--json", dest="as_json", action="store_true")

    dis_p = sub.add_parser("discard", help="Discard an unmerged Hermes worktree branch and record the decision.")
    dis_p.add_argument("task_id", help="Task ID to discard (e.g. run-1234abcd)")
    dis_p.add_argument("--repo", default=".", help="Target git repository path")
    dis_p.add_argument("--ledger", default=None, help="Explicit run ledger JSONL path")
    dis_p.add_argument("--ontology", default=None, help="Explicit ontology JSONL path")
    dis_p.add_argument("--actor", default="", help="Human operator name (defaults to $HERMES_OPERATOR or 'operator')")
    dis_p.add_argument("--reason", default="", help="Optional audit rationale for discarding")
    dis_p.add_argument("--json", dest="as_json", action="store_true")

    ver_p = sub.add_parser("verify", help="Verify a git checkout against original unmodified tests and offline secret scan.")
    ver_p.add_argument("--repo", default=".", help="Target git repository path")
    ver_p.add_argument("--base", default=None, help="Base git ref containing original tests (default: .hermes.toml or HEAD)")
    ver_p.add_argument("--check", action="append", default=None, help="Verification command (repeatable; defaults to .hermes.toml)")
    ver_p.add_argument("--sandbox", choices=("off", "best_effort", "strict"), default=None)
    ver_p.add_argument("--timeout", type=int, default=None)
    ver_p.add_argument("--no-secret-scan", action="store_true")
    ver_p.add_argument("--format", dest="output_format", choices=("text", "json", "github-pr"), default="text")
    ver_p.add_argument("--report-file", default=None, help="Optional file path to also write the rendered report")
    ver_p.add_argument("--json", dest="as_json", action="store_true")

    lin_p = sub.add_parser("lineage", help="Inspect operational ontology objects and Task -> Commit lineage graphs.")
    lin_p.add_argument("target_id", nargs="?", default=None, help="Optional object ID (e.g. task:run-1234abcd)")
    lin_p.add_argument("--repo", default=".", help="Repository path to resolve .hermes.toml ontology path")
    lin_p.add_argument("--ontology", default=None, help="Explicit ontology JSONL file path")
    lin_p.add_argument("--json", dest="as_json", action="store_true")

    con_p = sub.add_parser("console", help="Launch the live Foundry Operations Console (/ops) for this repository.")
    con_p.add_argument("--repo", default=".", help="Target repository path (default: current directory)")
    con_p.add_argument("--host", default="127.0.0.1")
    con_p.add_argument("--port", type=int, default=8765)
    con_p.add_argument("--db", default=None, help="SQLite hub database path (default: <repo>/.hermes/hub.sqlite)")
    con_p.add_argument("--ontology", default=None, help="Explicit ontology JSONL path")
    con_p.add_argument("--ledger", default=None, help="Explicit run ledger JSONL path")
    con_p.add_argument("--allow-insecure-no-auth", action="store_true", help="Local dev only: run without HERMES_ACCESS_TOKEN")

    pkt_p = sub.add_parser("packet", help="Build a bounded <=8 KB context packet for a fresh agent window.")
    pkt_p.add_argument("goal", help="Task goal or objective description")
    pkt_p.add_argument("--repo", default=".", help="Target git repository path")
    pkt_p.add_argument("--layer", default="", help="Target Hermes layer (kernel, policy, verify, adapters, approvals, control, cli)")
    pkt_p.add_argument("--allow-path", action="append", default=[], help="Allowed path scope (repeatable)")
    pkt_p.add_argument("--check", action="append", default=None, help="Owner-controlled verification command (repeatable; defaults to .hermes.toml)")
    pkt_p.add_argument("--base", default=None, help="Base git ref (default: .hermes.toml or HEAD)")
    pkt_p.add_argument("--failure-log", default=None, help="Optional prior failure log file (keeps last 100 lines)")
    pkt_p.add_argument("--max-bytes", type=int, default=DEFAULT_MAX_PACKET_BYTES)
    pkt_p.add_argument("--json", dest="as_json", action="store_true")

    sc_p = sub.add_parser("scorecard", help="Show Agent Reliability Scorecard (first-pass rate, anti-cheat catches, secret blocks).")
    sc_p.add_argument("--repo", default=".", help="Target repository path to resolve .hermes.toml ledger/ontology")
    sc_p.add_argument("--ledger", default=None, help="Explicit run ledger JSONL path")
    sc_p.add_argument("--ontology", default=None, help="Explicit ontology JSONL path")
    sc_p.add_argument("--filter-repo", default="", help="Filter metrics to a specific repository name")
    sc_p.add_argument("--json", dest="as_json", action="store_true")

    st_p = sub.add_parser("status", help="Show sandbox runtime availability, installed agent CLIs, and repo state.")
    st_p.add_argument("--repo", default=".")
    st_p.add_argument("--ledger", default=None)
    st_p.add_argument("--json", dest="as_json", action="store_true")

    return parser


def main(argv: Sequence[str] | None = None) -> int:
    parser = build_parser()
    args = parser.parse_args(list(argv) if argv is not None else None)
    if args.command == "init":
        return run_init_command(
            repo=args.repo,
            agent=args.agent,
            checks=args.check,
            sandbox=args.sandbox,
            force=args.force,
            as_json=args.as_json,
        )
    if args.command == "list":
        return run_list_command(
            repo=args.repo,
            ledger_file=args.ledger,
            pending=args.pending,
            limit=args.limit,
            as_json=args.as_json,
        )
    if args.command == "approve":
        return run_approve_command(
            task_id=args.task_id,
            repo=args.repo,
            ledger_file=args.ledger,
            ontology_file=args.ontology,
            actor=args.actor,
            reason=args.reason,
            as_json=args.as_json,
        )
    if args.command == "discard":
        return run_discard_command(
            task_id=args.task_id,
            repo=args.repo,
            ledger_file=args.ledger,
            ontology_file=args.ontology,
            actor=args.actor,
            reason=args.reason,
            as_json=args.as_json,
        )
    if args.command == "verify":
        return run_verify_command(
            repo=args.repo,
            base=args.base,
            checks=args.check,
            sandbox_mode=args.sandbox,
            timeout=args.timeout,
            no_secret_scan=args.no_secret_scan,
            output_format=args.output_format,
            report_file=args.report_file,
            as_json=args.as_json,
        )
    if args.command == "lineage":
        return run_lineage_command(
            target_id=args.target_id,
            repo=args.repo,
            ontology_file=args.ontology,
            as_json=args.as_json,
        )
    if args.command == "console":
        return run_console_command(
            repo=args.repo,
            host=args.host,
            port=args.port,
            db=args.db,
            ontology=args.ontology,
            ledger=args.ledger,
            allow_insecure_no_auth=args.allow_insecure_no_auth,
        )
    if args.command == "packet":
        return run_packet_command(
            goal=args.goal,
            repo=args.repo,
            checks=args.check,
            layer=args.layer,
            allowed_paths=args.allow_path,
            base_ref=args.base,
            failure_log=args.failure_log,
            max_bytes=args.max_bytes,
            as_json=args.as_json,
        )
    if args.command == "scorecard":
        return run_scorecard_command(
            repo=args.repo,
            ledger_file=args.ledger,
            ontology_file=args.ontology,
            filter_repo=args.filter_repo,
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
            max_retries=args.max_retries,
            as_json=args.as_json,
        )
    return run_status_command(repo=args.repo, ledger_file=args.ledger, as_json=args.as_json)
