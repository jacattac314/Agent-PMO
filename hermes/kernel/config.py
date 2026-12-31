"""Zero-dependency `.hermes.toml` repo config loader with fail-closed security guardrails."""

from __future__ import annotations

import ast
import importlib
import json
import re
import shlex
from dataclasses import dataclass
from pathlib import Path
from typing import Any

from hermes.kernel.worktree import run_git

CONFIG_FILENAME = ".hermes.toml"
ALLOWED_CONFIG_AGENTS = frozenset({"", "claude", "codex", "gemini"})
ALLOWED_CONFIG_SANDBOX = frozenset({"best_effort", "strict"})
ALLOWED_CONFIG_APPROVE = frozenset({"prompt", "no"})
ALLOWED_KEYS = frozenset({"checks", "agent", "sandbox", "approve", "timeout", "base", "ledger", "ontology"})
FORBIDDEN_CONFIG_KEYS = frozenset({"exec", "exec_cmd", "command", "shell"})
_FORBIDDEN_CHECK_FLAGS = frozenset({
    "--dangerously-skip-permissions",
    "--dangerously-bypass-approvals-and-sandbox",
    "--yolo",
    "--no-sandbox",
    "--disable-sandbox",
    "--allow-unsandboxed",
})


@dataclass(frozen=True)
class RepoConfig:
    checks: tuple[str, ...] = ()
    agent: str = ""
    sandbox: str | None = None
    approve: str | None = None
    timeout: int | None = None
    base: str | None = None
    ledger: str | None = None
    ontology: str | None = None
    source_path: Path | None = None


def _iter_outside_quotes(text: str):
    """Yield `(ch, outside)` tracking TOML `'...'` literal and `\"...\"` escaped strings."""
    in_quote, escaped = "", False
    for ch in text:
        if in_quote == '"':
            yield ch, False
            if escaped:
                escaped = False
            elif ch == "\\":
                escaped = True
            elif ch == '"':
                in_quote = ""
        elif in_quote == "'":
            yield ch, False
            if ch == "'":
                in_quote = ""
        else:
            if ch in ('"', "'"):
                in_quote = ch
                yield ch, False
            else:
                yield ch, True


def _strip_comment_outside_quotes(line: str) -> str:
    out: list[str] = []
    for ch, outside in _iter_outside_quotes(line):
        if outside and ch == "#":
            break
        out.append(ch)
    return "".join(out).strip()


def _bracket_depth_outside_quotes(text: str) -> int:
    depth = 0
    for ch, outside in _iter_outside_quotes(text):
        if outside and ch == "[":
            depth += 1
        elif outside and ch == "]":
            depth -= 1
    return depth


def _parse_toml_scalar_or_list(val: str, key: str) -> Any:
    if val.startswith("'") and val.endswith("'") and len(val) >= 2:
        if "'" in val[1:-1]:
            raise ValueError(f"Invalid TOML literal string for '{key}'")
        return val[1:-1]
    if val.startswith('"') and val.endswith('"') and len(val) >= 2:
        return ast.literal_eval(val)
    if val.startswith("[") and val.endswith("]"):
        inner = val[1:-1].strip()
        if not inner:
            return []
        items: list[Any] = []
        buf: list[str] = []
        for ch, outside in _iter_outside_quotes(inner):
            if outside and ch == ",":
                tok = "".join(buf).strip()
                if tok:
                    items.append(_parse_toml_scalar_or_list(tok, key))
                buf = []
            else:
                buf.append(ch)
        tail = "".join(buf).strip()
        if tail:
            items.append(_parse_toml_scalar_or_list(tail, key))
        return items
    if val in ("true", "false"):
        return val == "true"
    if re.fullmatch(r"-?[0-9]+", val):
        return int(val)
    raise ValueError(f"Unsupported TOML value for '{key}'")


def _parse_toml_fallback(raw: str) -> dict[str, Any]:
    """Quote/escape-aware zero-dep TOML parser fallback for Python 3.10."""
    root: dict[str, Any] = {}
    current: dict[str, Any] = root
    seen_sections: set[str] = set()
    lines, idx = raw.splitlines(), 0
    while idx < len(lines):
        line = _strip_comment_outside_quotes(lines[idx])
        idx += 1
        if not line:
            continue
        if line.startswith("[") and line.endswith("]"):
            sec = line[1:-1].strip()
            if not re.fullmatch(r"[A-Za-z0-9_.-]+", sec):
                raise ValueError(f"Invalid TOML section header at line {idx}")
            if sec in seen_sections:
                raise ValueError(f"Duplicate TOML section '[{sec}]'")
            seen_sections.add(sec)
            current = root.setdefault(sec, {})
            continue
        if "=" not in line:
            raise ValueError(f"Invalid TOML syntax at line {idx}")
        key, val = (p.strip() for p in line.split("=", 1))
        if not key or not re.fullmatch(r"[A-Za-z0-9_-]+", key):
            raise ValueError(f"Invalid TOML key at line {idx}")
        if key in current:
            raise ValueError(f"Duplicate TOML key '{key}'")
        while val.startswith("[") and _bracket_depth_outside_quotes(val) > 0 and idx < len(lines):
            nxt = _strip_comment_outside_quotes(lines[idx])
            idx += 1
            if nxt:
                val = f"{val} {nxt}"
        current[key] = _parse_toml_scalar_or_list(val, key)
    return root


def _parse_toml(raw: str) -> dict[str, Any]:
    try:
        tomllib = importlib.import_module("tomllib")
        return dict(tomllib.loads(raw))
    except ModuleNotFoundError:
        return _parse_toml_fallback(raw)


def _check_no_symlink_components(repo_root: Path, rel: Path, field_name: str) -> None:
    cur = repo_root
    for part in rel.parts:
        cur = cur / part
        if cur.is_symlink():
            raise ValueError(f".hermes.toml '{field_name}' must not traverse symlinks")


def _resolve_confined_path(repo_root: Path, raw_path: Any, field_name: str) -> str:
    if not isinstance(raw_path, str):
        raise ValueError(f".hermes.toml '{field_name}' must be a string path")
    text = raw_path.strip()
    if not text:
        raise ValueError(f".hermes.toml '{field_name}' must be a non-empty relative path")
    p = Path(text)
    if p.is_absolute():
        raise ValueError(f".hermes.toml '{field_name}' must be a relative path inside .hermes/")
    if ".." in p.parts:
        raise ValueError(f".hermes.toml '{field_name}' escapes repository root: {text}")
    if ".git" in p.parts:
        raise ValueError(f".hermes.toml '{field_name}' must not target .git/")
    if not p.parts or p.parts[0] != ".hermes" or len(p.parts) < 2:
        raise ValueError(f".hermes.toml '{field_name}' must stay inside .hermes/ (e.g. '.hermes/runs.jsonl')")
    _check_no_symlink_components(repo_root, p, field_name)
    root_resolved = repo_root.resolve()
    resolved = (root_resolved / p).resolve()
    hermes_dir = (root_resolved / ".hermes").resolve()
    if resolved == root_resolved or resolved == hermes_dir or hermes_dir not in resolved.parents:
        raise ValueError(f".hermes.toml '{field_name}' escapes .hermes/ directory: {text}")
    return str(resolved)


def _validate_check_command(cmd: str) -> str:
    try:
        tokens = shlex.split(cmd)
    except ValueError as exc:
        raise ValueError(f"Invalid check command syntax in {CONFIG_FILENAME}: {exc}") from exc
    if not tokens:
        raise ValueError(f"{CONFIG_FILENAME} 'checks' entries must be non-empty")
    for tok in tokens:
        flag = tok.split("=", 1)[0]
        if tok in _FORBIDDEN_CHECK_FLAGS or flag in _FORBIDDEN_CHECK_FLAGS:
            raise ValueError(f"Forbidden CLI flag '{flag}' in {CONFIG_FILENAME} checks")
    return cmd.strip()


def parse_repo_config_text(raw: str, repo_root: Path, *, source_path: Path | None = None) -> RepoConfig:
    """Parse and validate `.hermes.toml` text against all security invariants."""
    try:
        parsed = _parse_toml(raw)
    except Exception as exc:
        raise ValueError(f"Failed to parse {CONFIG_FILENAME}: {type(exc).__name__}") from exc

    if "hermes" in parsed:
        extra_top = set(parsed.keys()) - {"hermes"}
        if extra_top:
            raise ValueError(f"Unexpected top-level key(s)/section(s) in {CONFIG_FILENAME}: {', '.join(sorted(extra_top))}")
        section = parsed["hermes"]
    else:
        section = parsed

    if not isinstance(section, dict):
        raise ValueError(f"{CONFIG_FILENAME} must contain a [hermes] table or top-level keys")

    for bad_key in FORBIDDEN_CONFIG_KEYS:
        if bad_key in section:
            raise ValueError(f"Forbidden key '{bad_key}' in {CONFIG_FILENAME} (arbitrary commands must be passed via CLI)")
    unknown = set(section.keys()) - ALLOWED_KEYS
    if unknown:
        raise ValueError(f"Unknown key(s) in {CONFIG_FILENAME}: {', '.join(sorted(unknown))}")

    checks_raw = section.get("checks", [])
    if not isinstance(checks_raw, list) or not all(isinstance(c, str) and c.strip() for c in checks_raw):
        raise ValueError(f"{CONFIG_FILENAME} 'checks' must be a list of non-empty command strings")
    validated_checks = tuple(_validate_check_command(c) for c in checks_raw)

    agent_raw = section.get("agent", "")
    if not isinstance(agent_raw, str):
        raise ValueError(f"Invalid 'agent' in {CONFIG_FILENAME}: must be a string")
    agent = agent_raw.strip().lower()
    if agent not in ALLOWED_CONFIG_AGENTS:
        raise ValueError(f"Invalid 'agent' in {CONFIG_FILENAME}: '{agent}' (allowed: claude, codex, gemini)")

    sandbox: str | None = None
    if "sandbox" in section:
        if not isinstance(section["sandbox"], str):
            raise ValueError(f"Invalid 'sandbox' in {CONFIG_FILENAME}: must be a string")
        sandbox = section["sandbox"].strip().lower()
        if sandbox not in ALLOWED_CONFIG_SANDBOX:
            raise ValueError(
                f"Invalid 'sandbox' in {CONFIG_FILENAME}: '{sandbox}' (repo config allows only 'best_effort' or 'strict')"
            )

    approve: str | None = None
    if "approve" in section:
        if not isinstance(section["approve"], str):
            raise ValueError(f"Invalid 'approve' in {CONFIG_FILENAME}: must be a string")
        approve = section["approve"].strip().lower()
        if approve not in ALLOWED_CONFIG_APPROVE:
            raise ValueError(
                f"Invalid 'approve' in {CONFIG_FILENAME}: '{approve}' (auto-approval 'yes' is forbidden in repo config)"
            )

    timeout: int | None = None
    if "timeout" in section:
        timeout_raw = section["timeout"]
        if isinstance(timeout_raw, bool) or not isinstance(timeout_raw, int) or not (1 <= timeout_raw <= 3600):
            raise ValueError(f"Invalid 'timeout' in {CONFIG_FILENAME}: must be an integer between 1 and 3600")
        timeout = timeout_raw

    base: str | None = None
    if "base" in section:
        if not isinstance(section["base"], str):
            raise ValueError(f"Invalid 'base' git ref in {CONFIG_FILENAME}")
        base = section["base"].strip()
        if not base or base.startswith("-"):
            raise ValueError(f"Invalid 'base' git ref in {CONFIG_FILENAME}")

    ledger = _resolve_confined_path(repo_root, section["ledger"], "ledger") if "ledger" in section else None
    ontology = _resolve_confined_path(repo_root, section["ontology"], "ontology") if "ontology" in section else None

    return RepoConfig(
        checks=validated_checks,
        agent=agent,
        sandbox=sandbox,
        approve=approve,
        timeout=timeout,
        base=base,
        ledger=ledger,
        ontology=ontology,
        source_path=source_path,
    )


def load_repo_config(repo_dir: Path | str) -> RepoConfig:
    """Load and validate `<repo_dir>/.hermes.toml` if present (rejecting symlinks)."""
    repo_root = Path(repo_dir).expanduser().resolve()
    cfg_path = repo_root / CONFIG_FILENAME
    if cfg_path.is_symlink():
        raise ValueError(f"{CONFIG_FILENAME} must not be a symlink")
    if not cfg_path.is_file():
        return RepoConfig()
    return parse_repo_config_text(cfg_path.read_text(encoding="utf-8"), repo_root, source_path=cfg_path)


def load_repo_config_from_ref(repo_dir: Path | str, base_ref: str) -> RepoConfig:
    """Load `.hermes.toml` strictly from a trusted git ref (`git show <base_ref>:.hermes.toml`)."""
    repo_root = Path(repo_dir).expanduser().resolve()
    if not base_ref or base_ref.startswith("-"):
        raise ValueError(f"Invalid base ref '{base_ref}'")
    proc = run_git(repo_root, "show", f"{base_ref}:{CONFIG_FILENAME}")
    if proc.returncode != 0:
        return RepoConfig()
    return parse_repo_config_text(proc.stdout, repo_root, source_path=None)


def detect_repo_checks(repo_dir: Path | str) -> list[str]:
    """Heuristically detect owner verification commands for `hermes init`."""
    root = Path(repo_dir).expanduser().resolve()
    checks: list[str] = []
    pyproject = root / "pyproject.toml"
    has_pytest_cfg = (root / "pytest.ini").is_file() or (
        pyproject.is_file() and "pytest" in pyproject.read_text(encoding="utf-8", errors="ignore")
    )
    if has_pytest_cfg:
        checks.append("python3 -m pytest")
    elif (root / "tests").is_dir() and any((root / "tests").glob("test_*.py")):
        checks.append("python3 -m unittest discover -s tests")
    elif any(root.glob("test_*.py")):
        checks.append("python3 -m unittest discover -s . -p test_*.py")

    pkg_json = root / "package.json"
    if pkg_json.is_file():
        try:
            data = json.loads(pkg_json.read_text(encoding="utf-8"))
            test_script = str((data.get("scripts") or {}).get("test", "")).strip()
            if test_script and "no test specified" not in test_script.lower():
                checks.append("npm test")
        except Exception:
            pass

    if (root / "go.mod").is_file():
        checks.append("go test ./...")
    if (root / "Cargo.toml").is_file():
        checks.append("cargo test")
    return checks


def render_default_config(
    repo_dir: Path | str,
    *,
    agent: str = "claude",
    checks: list[str] | None = None,
    sandbox: str = "best_effort",
) -> str:
    """Render a ready-to-use `.hermes.toml` configuration string."""
    chosen_checks = [c.strip() for c in (checks or []) if c.strip()] or detect_repo_checks(repo_dir)
    if not chosen_checks:
        chosen_checks = ["python3 -m unittest discover -s tests"]
    for c in chosen_checks:
        _validate_check_command(c)
    norm_agent = (agent or "claude").strip().lower()
    if norm_agent not in ALLOWED_CONFIG_AGENTS:
        raise ValueError(f"Unsupported agent '{agent}'")
    norm_sandbox = (sandbox or "best_effort").strip().lower()
    if norm_sandbox not in ALLOWED_CONFIG_SANDBOX:
        raise ValueError(f"Unsupported sandbox '{sandbox}' for .hermes.toml")
    checks_toml = ", ".join(json.dumps(c) for c in chosen_checks)
    return (
        "# Hermes verifiable execution configuration\n"
        "# Note: `approve = \"yes\"` and `sandbox = \"off\"` are intentionally disallowed in repo config.\n"
        "[hermes]\n"
        f'agent = "{norm_agent}"\n'
        f"checks = [{checks_toml}]\n"
        f'sandbox = "{norm_sandbox}"\n'
        'approve = "prompt"\n'
        "timeout = 300\n"
        'base = "HEAD"\n'
        'ledger = ".hermes/runs.jsonl"\n'
        'ontology = ".hermes/ontology.jsonl"\n'
    )
