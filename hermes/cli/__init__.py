"""Developer-first zero-dependency `hermes` CLI (`init`, `run`, `verify`, `lineage`, `graph`, `packet`, `status`)."""

from __future__ import annotations

import argparse
from typing import Sequence

from hermes.cli.graph_cmd import QUESTIONS, run_graph_command
from hermes.cli.init_cmd import run_init_command
from hermes.cli.lineage_cmd import run_lineage_command
from hermes.cli.packet_cmd import run_packet_command
from hermes.cli.run_cmd import run_task_command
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
    run_p.add_argument("--ledger", default=None, help="JSONL ledger path (defaults to .hermes.toml)")
    run_p.add_argument("--ontology", default=None, help="JSONL operational ontology path (defaults to .hermes.toml)")
    run_p.add_argument("--keep-worktree", action="store_true", help="Keep unmerged worktree on disk for inspection")
    run_p.add_argument("--json", dest="as_json", action="store_true")

    ver_p = sub.add_parser("verify", help="Verify a git checkout against original unmodified tests and offline secret scan.")
    ver_p.add_argument("--repo", default=".", help="Target git repository path")
    ver_p.add_argument("--base", default=None, help="Base git ref containing original tests (default: .hermes.toml or HEAD)")
    ver_p.add_argument("--check", action="append", default=None, help="Verification command (repeatable; defaults to .hermes.toml)")
    ver_p.add_argument("--sandbox", choices=("off", "best_effort", "strict"), default=None)
    ver_p.add_argument("--timeout", type=int, default=None)
    ver_p.add_argument("--no-secret-scan", action="store_true")
    ver_p.add_argument("--json", dest="as_json", action="store_true")

    lin_p = sub.add_parser("lineage", help="Inspect operational ontology objects and Task -> Commit lineage graphs.")
    lin_p.add_argument("target_id", nargs="?", default=None, help="Optional object ID (e.g. task:run-1234abcd)")
    lin_p.add_argument("--repo", default=".", help="Repository path to resolve .hermes.toml ontology path")
    lin_p.add_argument("--ontology", default=None, help="Explicit ontology JSONL file path")
    lin_p.add_argument("--json", dest="as_json", action="store_true")

    gr_p = sub.add_parser("graph", help="Ask how findings, code, commits and runs are connected, in any Git repository.")
    gr_p.add_argument("question", nargs="?", default="summary", choices=(*QUESTIONS, "page"),
                      help="summary; show, impact (what depends on it) or why (its proof) of one thing; path between two; page writes it all as HTML")
    gr_p.add_argument("thing", nargs="?", default="", help="A name or id, e.g. worktree.py, #27, a commit or a topic")
    gr_p.add_argument("other", nargs="?", default="", help="The second thing, for path")
    gr_p.add_argument("--repo", default=".", help="Any folder inside the Git repository (default: current directory)")
    gr_p.add_argument("--ontology", default=None, help="Setup file (default: knowledge/ontology.json; without one, code and Git history only)")
    gr_p.add_argument("--depth", type=int, choices=range(1, 100), metavar="N", default=None, help="Steps to follow (default: 2 for impact, 8 for why)")
    gr_p.add_argument("--out", default=None, help="Where page writes (default: .hermes/graph.html)")
    gr_p.add_argument("--json", dest="as_json", action="store_true")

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
    if args.command == "lineage":
        return run_lineage_command(
            target_id=args.target_id,
            repo=args.repo,
            ontology_file=args.ontology,
            as_json=args.as_json,
        )
    if args.command == "graph":
        return run_graph_command(
            question=args.question,
            thing=args.thing,
            other=args.other,
            repo=args.repo,
            ontology_file=args.ontology,
            depth=args.depth,
            out=args.out,
            as_json=args.as_json,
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
    return run_status_command(repo=args.repo, ledger_file=args.ledger, as_json=args.as_json)
