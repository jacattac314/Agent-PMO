"""Bounded context task-packet builder for Hermes workers (stdlib-only)."""
from __future__ import annotations

import json
import re
from pathlib import Path
from typing import Any

from hermes.kernel.worktree import run_git

DEFAULT_MAX_PACKET_BYTES = 8192
MAX_FAILURE_TAIL_LINES = 100
_WORD_RE = re.compile(r"[a-z0-9_]{3,}")
_STOPWORDS = frozenset({"the", "and", "for", "with", "that", "this", "from", "into", "only", "must", "not", "all", "are"})
_VALID_LAYER_RE = re.compile(r"^[a-z][a-z0-9_]{0,31}$")


def _keywords(text: str) -> set[str]:
    return {w for w in _WORD_RE.findall((text or "").lower()) if w not in _STOPWORDS}


def _tail_lines(text: str, limit: int = MAX_FAILURE_TAIL_LINES) -> str:
    lines = (text or "").splitlines()
    if len(lines) <= limit:
        return "\n".join(lines)
    return "\n".join(lines[-limit:])


def _truncate_utf8(text: str, max_bytes: int, *, keep_tail: bool = False) -> tuple[str, bool]:
    raw = text.encode("utf-8")
    if len(raw) <= max_bytes:
        return text, False
    marker = "\n...[truncated]...\n"
    marker_bytes = len(marker.encode("utf-8"))
    if max_bytes <= marker_bytes:
        return raw[:max_bytes].decode("utf-8", errors="ignore"), True
    budget = max_bytes - marker_bytes
    if keep_tail:
        tail = raw[-budget:].decode("utf-8", errors="ignore")
        return marker.lstrip("\n") + tail, True
    head = raw[:budget].decode("utf-8", errors="ignore")
    return head + marker.rstrip("\n"), True


def _load_relevant_records(repo_path: Path, query: str, *, max_records: int = 5) -> list[dict[str, str]]:
    records_dir = repo_path / "knowledge" / "records"
    if not records_dir.is_dir():
        return []
    want = _keywords(query)
    if not want:
        return []
    loaded: dict[str, dict[str, Any]] = {}
    superseded: set[str] = set()
    for path in sorted(records_dir.glob("*.json")):
        try:
            rec = json.loads(path.read_text(encoding="utf-8"))
        except (OSError, json.JSONDecodeError):
            continue
        rid = str(rec.get("id") or path.stem)
        loaded[rid] = rec
        for old_id in rec.get("supersedes") or []:
            if isinstance(old_id, str):
                superseded.add(old_id)
    scored: list[tuple[int, str, dict[str, str]]] = []
    for rid, rec in loaded.items():
        if rid in superseded:
            continue
        topic = str(rec.get("topic") or "")
        claim = str(rec.get("claim") or "")
        value = str(rec.get("value") or "")
        kind = str(rec.get("kind") or "")
        topic_hits = len(want & _keywords(topic.replace(".", " ")))
        body_hits = len(want & _keywords(f"{claim} {value}"))
        score = topic_hits * 3 + body_hits
        if score > 0:
            scored.append((score, topic, {"topic": topic, "kind": kind, "value": value, "claim": claim[:240]}))
    scored.sort(key=lambda item: (-item[0], item[1]))
    return [item[2] for item in scored[: max(0, max_records)]]


def _read_layer_contract(repo_path: Path, target_layer: str) -> str:
    layer = (target_layer or "").strip().lower()
    if not layer or not _VALID_LAYER_RE.fullmatch(layer):
        return ""
    contract_path = repo_path / "hermes" / layer / "AGENTS.md"
    if not contract_path.is_file():
        return ""
    try:
        return contract_path.read_text(encoding="utf-8").strip()
    except OSError:
        return ""


def _resolve_base_sha(repo_path: Path, base_ref: str = "HEAD") -> str:
    res = run_git(repo_path, "rev-parse", base_ref)
    return res.stdout.strip() if res.returncode == 0 else ""


def _render_markdown(
    *,
    goal: str,
    base_sha: str,
    target_layer: str,
    allowed_paths: list[str],
    checks: list[str],
    layer_contract: str,
    relevant_records: list[dict[str, str]],
    diff_stat: str,
    failure_tail: str,
) -> str:
    sections: list[str] = [
        "# Hermes Task Packet",
        f"- **Goal:** {goal}",
        f"- **Base SHA:** `{base_sha or 'unknown'}`",
    ]
    if target_layer:
        sections.append(f"- **Target layer:** `hermes/{target_layer}/`")
    if allowed_paths:
        sections.append("- **Allowed paths:** " + ", ".join(f"`{p}`" for p in allowed_paths))
    if checks:
        sections.append("- **Verification checks (owner-controlled):**\n" + "\n".join(f"  - `{c}`" for c in checks))
    if layer_contract:
        sections.append(f"## Layer Contract (`hermes/{target_layer}/AGENTS.md`)\n{layer_contract}")
    if relevant_records:
        rec_lines = [f"- `{r['topic']}` = `{r['value']}` ({r['kind']}): {r['claim']}" for r in relevant_records]
        sections.append("## Relevant Decisions & Constraints\n" + "\n".join(rec_lines))
    if diff_stat:
        sections.append(f"## Prior Attempt Diff Stat\n```text\n{diff_stat}\n```")
    if failure_tail:
        sections.append(f"## Prior Attempt Failure Tail (<= {MAX_FAILURE_TAIL_LINES} lines)\n```text\n{failure_tail}\n```")
    sections.append(
        "## Rules\n"
        "- Work only inside this isolated worktree. Do not edit existing tests to make them pass; add new tests.\n"
        "- Do not read full STATE.json/MEMORY.md; query `scripts/knowledge.py search` only if needed.\n"
        "- Do not push or merge; owner approves all merges."
    )
    return "\n\n".join(sections) + "\n"


def build_task_packet(
    *,
    repo_path: Path | str,
    goal: str,
    checks: list[str],
    target_layer: str = "",
    allowed_paths: list[str] | None = None,
    base_ref: str = "HEAD",
    diff_stat: str = "",
    failure_output: str = "",
    max_bytes: int = DEFAULT_MAX_PACKET_BYTES,
    max_records: int = 5,
) -> dict[str, Any]:
    """Build a deterministic, byte-bounded task packet for a fresh agent window."""
    root = Path(repo_path).expanduser().resolve()
    cap = max(512, int(max_bytes))
    clean_goal = " ".join((goal or "").strip().split())
    clean_layer = (target_layer or "").strip().lower()
    clean_paths = [p.strip() for p in (allowed_paths or []) if p and p.strip()]
    clean_checks = [c.strip() for c in (checks or []) if c and c.strip()]
    base_sha = _resolve_base_sha(root, base_ref)

    layer_contract = _read_layer_contract(root, clean_layer)
    relevant_records = _load_relevant_records(root, f"{clean_goal} {clean_layer}", max_records=max_records)
    clean_diff_stat = (diff_stat or "").strip()[:1200]
    failure_tail = _tail_lines(failure_output, limit=MAX_FAILURE_TAIL_LINES)
    truncated = len((failure_output or "").splitlines()) > MAX_FAILURE_TAIL_LINES

    def render() -> str:
        return _render_markdown(
            goal=clean_goal,
            base_sha=base_sha,
            target_layer=clean_layer,
            allowed_paths=clean_paths,
            checks=clean_checks,
            layer_contract=layer_contract,
            relevant_records=relevant_records,
            diff_stat=clean_diff_stat,
            failure_tail=failure_tail,
        )

    markdown = render()
    if len(markdown.encode("utf-8")) > cap:
        truncated = True
        # Trim lower-priority sections first while preserving goal, base SHA, checks, and newest failure lines.
        if layer_contract and len(layer_contract.encode("utf-8")) > cap // 4:
            layer_contract, _ = _truncate_utf8(layer_contract, max(160, cap // 4))
            markdown = render()
        if len(markdown.encode("utf-8")) > cap and relevant_records:
            relevant_records = relevant_records[:2]
            markdown = render()
        if len(markdown.encode("utf-8")) > cap and failure_tail:
            overhead = len(
                _render_markdown(
                    goal=clean_goal,
                    base_sha=base_sha,
                    target_layer=clean_layer,
                    allowed_paths=clean_paths,
                    checks=clean_checks,
                    layer_contract=layer_contract,
                    relevant_records=relevant_records,
                    diff_stat=clean_diff_stat,
                    failure_tail="",
                ).encode("utf-8")
            )
            tail_budget = max(120, cap - overhead - 80)
            failure_tail, _ = _truncate_utf8(failure_tail, tail_budget, keep_tail=True)
            markdown = render()
        if len(markdown.encode("utf-8")) > cap:
            markdown, _ = _truncate_utf8(markdown, cap)

    return {
        "goal": clean_goal,
        "base_sha": base_sha,
        "target_layer": clean_layer,
        "allowed_paths": clean_paths,
        "checks": clean_checks,
        "layer_contract": layer_contract,
        "relevant_records": relevant_records,
        "diff_stat": clean_diff_stat,
        "failure_tail": failure_tail,
        "truncated": truncated,
        "bytes": len(markdown.encode("utf-8")),
        "max_bytes": cap,
        "markdown": markdown,
    }
