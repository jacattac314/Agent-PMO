"""Authorization policy, workspace boundary guardrails, and non-delegable safety checks."""
from __future__ import annotations

import os
import re
from pathlib import Path

STRIP_ENV_KEYS = {
    "ANTHROPIC_API_KEY",
    "OPENAI_API_KEY",
    "GEMINI_API_KEY",
    "GOOGLE_API_KEY",
    "CLAUDE_API_KEY",
}

FORBIDDEN_CLI_FLAGS = {
    "--dangerously-skip-permissions",
    "--allow-dangerously-skip-permissions",
    "--dangerously-bypass-approvals-and-sandbox",
    "bypassPermissions",
    "danger-full-access",
}

_UNAUTHORIZED_PATTERNS: list[tuple[re.Pattern[str], str]] = [
    (re.compile(r"\bgit\s+push\b", re.I), "pushing code to a remote repository"),
    (re.compile(r"\bmerge\s+(?:into|to)\s+main\b|\bauto[- ]?merge\b", re.I), "merging directly into main"),
    (re.compile(r"\brm\s+-[a-z]*r[a-z]*f\b|\brm\s+-rf\b|\bgit\s+reset\s+--hard\b|\bdrop\s+(?:table|database)\b", re.I), "destructive filesystem or git operation"),
    (re.compile(r"\b(?:purchase|buy|upgrade\s+(?:plan|billing)|spend\s+money|add\s+credits)\b", re.I), "spending or billing action"),
    (re.compile(r"\b(?:sudo\s+\S+|launchctl\s+(?:load|bootstrap|enable|bootout)|crontab\b|defaults\s+write)\b", re.I), "privileged system or persistent service change"),
    (re.compile(r"\b(?:pip\s+install|brew\s+install|npm\s+install\s+-g)\b", re.I), "installing external dependencies without approval"),
    (re.compile(r"\b(?:send\s+(?:an?\s+)?(?:imessage|email|sms|slack|tweet)|osascript\b)\b", re.I), "external communication or AppleScript execution"),
    (re.compile(r"\b(?:expose|print|cat|commit)\b[^\n]*(?:\.env|secret|api[_-]?key|token|private\s+key)\b", re.I), "accessing or exposing secrets"),
]

_NEGATION_RE = re.compile(r"\b(?:not|never|don't|dont|avoid|without)\s+$", re.I)


def get_allowed_roots(override: list[Path] | None = None) -> list[Path]:
    if override is not None:
        return [p.expanduser().resolve() for p in override]
    raw = os.environ.get("ALLOWED_PROJECT_ROOTS", str(Path.home() / "Projects"))
    roots = [Path(item.strip()).expanduser().resolve() for item in raw.split(",") if item.strip()]
    return roots or [(Path.home() / "Projects").resolve()]


def is_repo_authorized(repo_path: Path | str, allowed_roots: list[Path] | None = None) -> bool:
    target = Path(repo_path).expanduser().resolve()
    roots = get_allowed_roots(allowed_roots)
    for root in roots:
        try:
            target.relative_to(root)
            return True
        except ValueError:
            for wt_dir in (root / ".hermes-controller-worktrees", root.parent / ".hermes-controller-worktrees"):
                try:
                    target.relative_to(wt_dir.resolve())
                    return True
                except ValueError:
                    continue
    return False


def check_task_authorization(
    *,
    repo_path: Path | str,
    title: str,
    description: str = "",
    acceptance_criteria: str = "",
    test_command: str = "",
    allowed_roots: list[Path] | None = None,
) -> str | None:
    """Return a non-empty denial reason if the task is unauthorized or requires explicit operator approval."""
    if not is_repo_authorized(repo_path, allowed_roots=allowed_roots):
        return f"repository path outside ALLOWED_PROJECT_ROOTS: {Path(repo_path).expanduser().resolve()}"

    combined = "\n".join([title, description, acceptance_criteria, test_command])
    for pat, reason in _UNAUTHORIZED_PATTERNS:
        m = pat.search(combined)
        if not m:
            continue
        prefix = combined[max(0, m.start() - 24) : m.start()]
        if _NEGATION_RE.search(prefix):
            continue
        return f"unauthorized action requires operator approval: {reason}"
    return None


def clean_subprocess_env() -> dict[str, str]:
    env = dict(os.environ)
    for key in STRIP_ENV_KEYS:
        env.pop(key, None)
    path_parts = [
        str(Path.home() / ".local" / "bin"),
        "/opt/homebrew/bin",
        "/usr/local/bin",
        env.get("PATH", ""),
    ]
    env["PATH"] = ":".join(p for p in path_parts if p)
    env["PYTHONDONTWRITEBYTECODE"] = "1"
    return env
