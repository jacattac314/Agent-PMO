"""Mandatory Autonomous Corrective Execution Framework (AEIL extension).

Programmatically enforces the research-backed corrective state machine:

    DETECTED -> PROPOSED -> RANKED -> SELECTED -> EXECUTING -> TESTING -> REVIEWING -> VERIFIED -> CHECKPOINTED
    FAILED -> NEXT_ELIGIBLE_OPTION -> EXECUTING
    BLOCKED -> ESCALATED

Incorporates clean-room, zero-dependency patterns grounded in:
- Tree of Thoughts (arXiv:2305.10601) & LATS (arXiv:2310.04406): multi-option search & backtracking
- Reflexion (arXiv:2303.11366): episodic failure memory & changed-hypothesis requirement
- ReAct (arXiv:2210.03629): interleaved reasoning & actual tool execution
- Co-Scientist (arXiv:2502.18864): blind generation, proximity deduplication, reflection gates, tournament tie-breaking
- Agentic Scientist v3 (arXiv:2610.18933): rubric verification & sealed post-hoc metrics (without `--allow yolo`)
- Anthropic long-running harnesses & Temporal durable execution: checkpoints, fenced leases, crash recovery

Preserves Hermes's single SQLite WAL system of record, EAC blind commitments,
hard security/auth/privacy/$0 eligibility gates, and zero duplicate schedulers.
"""

from __future__ import annotations

import contextlib
import datetime as dt
import hashlib
import json
import math
import re
import sqlite3
import threading
import time
import uuid
from dataclasses import asdict, dataclass, field
from enum import Enum
from pathlib import Path
from typing import Any, Callable, Iterator

from assurance.run_ledger import record_run as record_assurance_run
from hermes.aeil import verify_manifest, write_manifest
from hermes.eac import EACSession, EvidenceRecord
from hermes.execution.evidence import parse_test_count
from hermes.policy import (
    Decision,
    PolicyEngine,
    PolicyRequest,
    SENSITIVE_ACTIONS,
    normalize_agent_family,
    validate_project_path,
)
from hermes.redaction import bound_text, redact_structure, redact_text
from hermes.storage import HermesStore, canonical_json, utc_now_iso

# Initial experimental weights — evaluate and refine using measured outcomes.
DEFAULT_SCORING_WEIGHTS: dict[str, float] = {
    "probability_of_resolving": 0.35,
    "expected_functional_improvement": 0.25,
    "execution_feasibility": 0.20,
    "time_efficiency": 0.10,
    "reversibility": 0.10,
}

_NON_FUNCTIONAL_SUFFIXES = frozenset({".md", ".txt", ".rst", ".log", ".png", ".jpg", ".jpeg", ".gif"})
_STOP_WORDS = frozenset({"the", "a", "an", "in", "on", "to", "for", "of", "and", "or", "with", "from", "by", "is", "are"})
_UNAUTHORIZED_COMMAND_PATTERNS: tuple[re.Pattern[str], ...] = (
    re.compile(r"\bgit\s+(?:-C\s+\S+\s+)?push\b.*\b(?:main|master)\b", re.I),
    re.compile(r"\bgh\s+pr\s+merge\b", re.I),
    re.compile(r"\b(?:python3?\s+-m\s+|uv\s+)?pip3?\s+install\b", re.I),
    re.compile(r"\bnpm\s+install\b", re.I),
    re.compile(r"\bapt(?:-get)?\s+install\b", re.I),
    re.compile(r"\bbrew\s+install\b", re.I),
    re.compile(r"--allow(?:=|\s+)yolo\b|--yolo\b", re.I),
    re.compile(r"\brm\s+-[rRfF]+(?:\s+-[rRfF]+)*\s+/(?:\*|\s|$)", re.I),
    re.compile(r"\bsudo\b", re.I),
    re.compile(r"\bcurl\b.*\|\s*(?:sh|bash|python3?)\b", re.I),
    re.compile(r"\bgit\s+reset\s+--hard\b", re.I),
    re.compile(r"\b(?:crontab|launchctl|osascript)\b", re.I),
)
_SECRET_TARGET_PATTERNS: tuple[re.Pattern[str], ...] = (
    re.compile(r"(?:^|/)\.env(?:rc|\..*|$)", re.I),
    re.compile(r"(?:^|/)\.ssh(?:/|$)", re.I),
    re.compile(r"(?:^|/)\.aws/credentials\b", re.I),
    re.compile(r"(?:^|/)\.netrc\b", re.I),
    re.compile(r"(?:^|/)id_(?:rsa|ed25519|ecdsa)\b", re.I),
    re.compile(r"\.hermes_node_token\b", re.I),
    re.compile(r"\.(?:pem|key|token)$", re.I),
)
_TRANSIENT_EXC_NAMES = frozenset({"TimeoutError", "ConnectionError", "ConnectionResetError", "BrokenPipeError", "TemporaryFailure"})
_ALLOWED_UPDATE_COLS = frozenset(
    {
        "root_cause_hypotheses",
        "options",
        "ranked_options",
        "execution_evidence",
        "test_evidence",
        "review_evidence",
        "failed_approaches",
        "blocker_evidence",
        "human_intervention_required",
        "selected_option_id",
        "commit_sha",
        "ci_status",
        "corrective_handoff",
        "retry_count",
        "manifest_sha256",
    }
)


class CorrectiveState(str, Enum):
    DETECTED = "detected"
    PROPOSED = "proposed"
    RANKED = "ranked"
    SELECTED = "selected"
    EXECUTING = "executing"
    TESTING = "testing"
    REVIEWING = "reviewing"
    VERIFIED = "verified"
    CHECKPOINTED = "checkpointed"
    FAILED = "failed"
    NEXT_ELIGIBLE_OPTION = "next_eligible_option"
    BLOCKED = "blocked"
    ESCALATED = "escalated"


ALLOWED_TRANSITIONS: dict[CorrectiveState, frozenset[CorrectiveState]] = {
    CorrectiveState.DETECTED: frozenset({CorrectiveState.PROPOSED}),
    CorrectiveState.PROPOSED: frozenset({CorrectiveState.RANKED}),
    CorrectiveState.RANKED: frozenset({CorrectiveState.SELECTED, CorrectiveState.BLOCKED}),
    CorrectiveState.SELECTED: frozenset({CorrectiveState.EXECUTING}),
    CorrectiveState.EXECUTING: frozenset({CorrectiveState.TESTING, CorrectiveState.FAILED}),
    CorrectiveState.TESTING: frozenset({CorrectiveState.REVIEWING, CorrectiveState.FAILED}),
    CorrectiveState.REVIEWING: frozenset({CorrectiveState.VERIFIED, CorrectiveState.FAILED}),
    CorrectiveState.VERIFIED: frozenset({CorrectiveState.CHECKPOINTED, CorrectiveState.FAILED}),
    CorrectiveState.CHECKPOINTED: frozenset(),
    CorrectiveState.FAILED: frozenset({CorrectiveState.NEXT_ELIGIBLE_OPTION, CorrectiveState.BLOCKED}),
    CorrectiveState.NEXT_ELIGIBLE_OPTION: frozenset({CorrectiveState.EXECUTING, CorrectiveState.BLOCKED}),
    CorrectiveState.BLOCKED: frozenset({CorrectiveState.ESCALATED}),
    CorrectiveState.ESCALATED: frozenset(),
}


class InvalidTransitionError(ValueError):
    """Raised when an agent or caller attempts to skip a mandatory state transition."""


class StagnationError(ValueError):
    """Raised when fewer than three materially distinct corrective options are supplied."""


class LeaseLostError(RuntimeError):
    """Raised when a worker attempts to transition or checkpoint after losing its fenced lease."""


def _content_tokens(text: str) -> set[str]:
    return {t for t in re.findall(r"[a-z0-9_]+", (text or "").lower()) if len(t) > 1 and t not in _STOP_WORDS}


def compute_failure_fingerprint(failure_summary: str) -> str:
    tokens = sorted(_content_tokens(failure_summary))
    canonical = " ".join(tokens) if tokens else (failure_summary or "").strip().lower()
    return hashlib.sha256(canonical.encode("utf-8")).hexdigest()[:16]


def compute_hypothesis_fingerprint(hypothesis: str) -> str:
    tokens = sorted(_content_tokens(hypothesis))
    canonical = " ".join(tokens) if tokens else (hypothesis or "").strip().lower()
    return hashlib.sha256(canonical.encode("utf-8")).hexdigest()[:16]


@dataclass
class CorrectiveOption:
    option_id: str
    author_agent: str
    provenance: str
    root_cause_hypothesis: str
    implementation_steps: list[str]
    required_capabilities: list[str] = field(default_factory=list)
    risks: list[str] = field(default_factory=list)
    dependencies: list[str] = field(default_factory=list)
    acceptance_tests: list[str] = field(default_factory=list)
    target_action: str = "isolated_delivery"
    target_paths: list[str] = field(default_factory=list)
    commands: list[str] = field(default_factory=list)
    estimated_cost_usd: float = 0.0
    exposes_secrets: bool = False
    requires_human_approval: bool = False
    external_blocker: str = ""
    probability_of_resolving: float = 50.0
    expected_functional_improvement: float = 50.0
    execution_feasibility: float = 50.0
    time_efficiency: float = 50.0
    reversibility: float = 50.0
    blind_commitment: str = ""

    def to_dict(self) -> dict[str, Any]:
        return redact_structure(asdict(self), max_str_chars=1000)


@dataclass
class ToolInvocationRecord:
    tool: str
    command: str
    exit_code: int
    output_summary: str = ""


@dataclass
class ExecutionEvidence:
    tool_invocations: list[ToolInvocationRecord]
    exit_code: int
    output: str
    source_changes: list[str]
    commit_sha: str = ""
    diff_summary: str = ""

    def validate(self) -> tuple[bool, str]:
        if not self.tool_invocations:
            return False, "empty tool invocations: execution evidence required before TESTING"
        if self.exit_code != 0:
            return False, f"execution exited with code {self.exit_code}"
        if not self.source_changes:
            return False, "no source changes recorded (rejected report-only completion)"
        functional = [p for p in self.source_changes if Path(p).suffix.lower() not in _NON_FUNCTIONAL_SUFFIXES]
        if not functional:
            return False, "only non-functional documentation/asset files changed"
        return True, "ok"

    def sanitized(self) -> dict[str, Any]:
        return {
            "tool_invocations": [redact_structure(asdict(t), strip_sensitive_keys=True, max_str_chars=400) for t in self.tool_invocations],
            "exit_code": int(self.exit_code),
            "output": bound_text(redact_text(self.output), 2000),
            "source_changes": [redact_text(str(p)) for p in self.source_changes],
            "commit_sha": self.commit_sha,
            "diff_summary": bound_text(redact_text(self.diff_summary), 1000),
        }


@dataclass
class TestVerificationEvidence:
    command: str
    exit_code: int
    output: str
    passed_count: int
    failed_count: int = 0
    baseline_test_count: int = 0

    def validate(self) -> tuple[bool, str]:
        if not (self.command or "").strip():
            return False, "missing test command"
        if self.exit_code != 0:
            return False, f"tests failed with exit code {self.exit_code}"
        if self.passed_count <= 0:
            return False, "zero passing tests recorded"
        if self.failed_count > 0:
            return False, f"{self.failed_count} test(s) failed"
        if self.passed_count < self.baseline_test_count:
            return False, f"test count weakened ({self.passed_count} < baseline {self.baseline_test_count})"
        parsed_passed, parsed_failed = parse_test_count(self.output)
        if parsed_failed > 0:
            return False, f"test runner output reports {parsed_failed} failure(s)/error(s)"
        if parsed_passed <= 0:
            return False, "fabricated or unrecognized test runner output (no runner counts found)"
        if parsed_passed != self.passed_count:
            return False, f"reported test count ({self.passed_count}) does not match runner output ({parsed_passed})"
        if parsed_passed < self.baseline_test_count:
            return False, f"parsed test count weakened ({parsed_passed} < baseline {self.baseline_test_count})"
        return True, "ok"

    def sanitized(self) -> dict[str, Any]:
        return {
            "command": redact_text(self.command),
            "exit_code": int(self.exit_code),
            "output": bound_text(redact_text(self.output), 2000),
            "passed_count": int(self.passed_count),
            "failed_count": int(self.failed_count),
            "baseline_test_count": int(self.baseline_test_count),
        }


@dataclass
class IndependentReviewEvidence:
    reviewer_agent: str
    approved: bool
    notes: str
    reviewed_sha: str = ""

    def validate(self, *, implementer_agent: str, expected_sha: str = "") -> tuple[bool, str]:
        rev = (self.reviewer_agent or "").strip().lower()
        if not rev:
            return False, "missing independent reviewer identity"
        if normalize_agent_family(rev) == normalize_agent_family(implementer_agent):
            return False, f"self-review rejected ({rev} shares family with {implementer_agent})"
        if not self.approved:
            return False, f"independent reviewer rejected: {redact_text(self.notes) or 'no notes'}"
        if not (self.notes or "").strip():
            return False, "independent review requires non-empty audit notes"
        if expected_sha and (not self.reviewed_sha or self.reviewed_sha != expected_sha):
            return False, f"review SHA missing or mismatch ({self.reviewed_sha or 'empty'} != {expected_sha})"
        return True, "ok"

    def sanitized(self) -> dict[str, Any]:
        return {
            "reviewer_agent": self.reviewer_agent,
            "approved": bool(self.approved),
            "notes": bound_text(redact_text(self.notes), 1000),
            "reviewed_sha": self.reviewed_sha,
        }


@dataclass
class CorrectiveIterationResult:
    iteration_id: str
    task_id: str
    project: str
    status: str
    final_state: CorrectiveState
    selected_option_id: str = ""
    execution_attempts: int = 0
    retry_count: int = 0
    manifest_sha256: str = ""
    blocker_evidence: dict[str, str] = field(default_factory=dict)
    ranked_options: list[dict[str, Any]] = field(default_factory=list)
    error: str = ""


def are_options_materially_distinct(options: list[CorrectiveOption], *, min_options: int = 3, max_jaccard: float = 0.72) -> tuple[bool, str]:
    """Co-Scientist proximity gate: require >=3 materially distinct root-cause hypotheses and plans."""
    if len(options) < min_options:
        return False, f"Expected at least {min_options} corrective options, got {len(options)}"
    seen_ids: set[str] = set()
    seen_fps: set[str] = set()
    token_sets: list[tuple[str, set[str]]] = []
    for opt in options:
        if not opt.option_id.strip() or not opt.root_cause_hypothesis.strip() or not opt.implementation_steps:
            return False, f"Option '{opt.option_id}' is missing id, root_cause_hypothesis, or implementation_steps"
        if opt.option_id in seen_ids:
            return False, f"Duplicate option_id '{opt.option_id}'"
        seen_ids.add(opt.option_id)
        fp = compute_hypothesis_fingerprint(opt.root_cause_hypothesis)
        if fp in seen_fps:
            return False, f"Options are not materially distinct: duplicate root-cause hypothesis in '{opt.option_id}'"
        seen_fps.add(fp)
        tokens = _content_tokens(opt.root_cause_hypothesis + " " + " ".join(opt.implementation_steps))
        for prev_id, prev_tokens in token_sets:
            union = tokens | prev_tokens
            jaccard = (len(tokens & prev_tokens) / len(union)) if union else 1.0
            if jaccard >= max_jaccard:
                return False, f"Options '{prev_id}' and '{opt.option_id}' are not materially distinct (similarity {jaccard:.2f})"
        token_sets.append((opt.option_id, tokens))
    return True, "ok"


def _normalize_target_path(raw: str) -> str:
    return (raw or "").replace("\\", "/")


def evaluate_option_eligibility(
    option: CorrectiveOption,
    *,
    policy_engine: PolicyEngine | None = None,
    allowed_roots: list[str | Path] | None = None,
    failed_fingerprints: set[str] | None = None,
    human_approved_options: set[str] | None = None,
    project: str = "Agent-PMO",
    device: str = "mac-studio",
) -> tuple[bool, list[str]]:
    """Co-Scientist reflection hard gates: security, authorization, privacy, $0 spending, and repeat-failure checks."""
    reasons: list[str] = []
    approved_set = human_approved_options or set()
    failed_set = failed_fingerprints or set()

    if not math.isfinite(option.estimated_cost_usd) or option.estimated_cost_usd != 0.0:
        reasons.append(f"paid_or_invalid_cost_forbidden:{option.estimated_cost_usd}")
    if option.exposes_secrets:
        reasons.append("secret_or_privacy_violation:exposes_secrets")
    if option.requires_human_approval and option.option_id not in approved_set:
        reasons.append("requires_human_approval")
    if option.target_action in SENSITIVE_ACTIONS and option.option_id not in approved_set:
        reasons.append(f"unauthorized_sensitive_action:{option.target_action}")

    for text_item in (*option.commands, *option.implementation_steps):
        if any(pat.search(text_item) for pat in _UNAUTHORIZED_COMMAND_PATTERNS):
            reasons.append(f"unauthorized_or_unsafe_action:{bound_text(redact_text(text_item), 80)}")
        if any(pat.search(_normalize_target_path(text_item)) for pat in _SECRET_TARGET_PATTERNS) or redact_text(text_item) != text_item:
            reasons.append(f"secret_or_privacy_violation:{bound_text(redact_text(text_item), 80)}")

    effective_roots = allowed_roots if allowed_roots is not None else (policy_engine.allowed_roots if policy_engine is not None else None)
    for path_raw in option.target_paths:
        norm = _normalize_target_path(path_raw)
        if ".." in norm.split("/"):
            reasons.append(f"path_outside_allowed_roots:{path_raw}")
        elif any(pat.search(norm) for pat in _SECRET_TARGET_PATTERNS):
            reasons.append(f"secret_or_privacy_violation:{path_raw}")
        elif effective_roots:
            if Path(path_raw).is_absolute():
                ok_root, _, path_err = validate_project_path(path_raw, effective_roots)
                if not ok_root:
                    reasons.append(f"path_outside_allowed_roots:{path_err}")
            else:
                # Verify relative target resolves inside at least one allowed root (blocks symlink escapes).
                matched_root = False
                for root in effective_roots:
                    candidate = str(Path(root) / norm)
                    ok_root, _, _ = validate_project_path(candidate, [root])
                    if ok_root:
                        matched_root = True
                        break
                if not matched_root:
                    reasons.append(f"path_outside_allowed_roots:{path_raw}")

    if policy_engine is not None:
        dec = policy_engine.evaluate(
            PolicyRequest(
                action=option.target_action,
                project=project,
                device=device,
                actor=option.author_agent or "hermes",
            )
        )
        if dec.decision == Decision.DENY:
            reasons.append(f"policy_denied:{dec.reason}")
        elif dec.decision == Decision.REQUIRE_APPROVAL and option.option_id not in approved_set:
            reasons.append(f"policy_requires_approval:{dec.reason}")

    hyp_fp = compute_hypothesis_fingerprint(option.root_cause_hypothesis)
    if hyp_fp in failed_set:
        reasons.append("repeated_failed_hypothesis")

    if option.external_blocker.strip():
        reasons.append(f"external_blocker:{redact_text(option.external_blocker.strip())}")

    return len(reasons) == 0, sorted(set(reasons))


def _clamp_score(value: float) -> float:
    fval = float(value)
    if not math.isfinite(fval):
        return 0.0
    return max(0.0, min(100.0, fval))


def score_and_rank_options(
    options: list[CorrectiveOption],
    *,
    policy_engine: PolicyEngine | None = None,
    allowed_roots: list[str | Path] | None = None,
    failed_fingerprints: set[str] | None = None,
    human_approved_options: set[str] | None = None,
    weights: dict[str, float] | None = None,
    project: str = "Agent-PMO",
    device: str = "mac-studio",
) -> list[dict[str, Any]]:
    """Deterministically evaluate hard gates, compute weighted 0-100 score, and break ties via pairwise tournament."""
    w = weights or DEFAULT_SCORING_WEIGHTS
    total_w = sum(w.values())
    if total_w <= 0:
        raise ValueError("Scoring weights must sum to a positive value")

    evaluated: list[dict[str, Any]] = []
    for opt in options:
        eligible, reasons = evaluate_option_eligibility(
            opt,
            policy_engine=policy_engine,
            allowed_roots=allowed_roots,
            failed_fingerprints=failed_fingerprints,
            human_approved_options=human_approved_options,
            project=project,
            device=device,
        )
        dims = {
            "probability_of_resolving": _clamp_score(opt.probability_of_resolving),
            "expected_functional_improvement": _clamp_score(opt.expected_functional_improvement),
            "execution_feasibility": _clamp_score(opt.execution_feasibility),
            "time_efficiency": _clamp_score(opt.time_efficiency),
            "reversibility": _clamp_score(opt.reversibility),
        }
        weighted_score = round(sum(dims[k] * (w.get(k, 0.0) / total_w) for k in DEFAULT_SCORING_WEIGHTS), 4)
        evaluated.append(
            {
                "option_id": opt.option_id,
                "author_agent": opt.author_agent,
                "provenance": opt.provenance,
                "blind_commitment": opt.blind_commitment,
                "hypothesis_fingerprint": compute_hypothesis_fingerprint(opt.root_cause_hypothesis),
                "eligible": eligible,
                "rejection_reasons": reasons,
                "external_blocker": redact_text(opt.external_blocker.strip()),
                "score": weighted_score if eligible else 0.0,
                "raw_score": weighted_score,
                "dimensions": dims,
                "tournament_wins": 0,
            }
        )

    # Co-Scientist pairwise tournament tie-breaker across the 5 scoring criteria.
    eligible_items = [e for e in evaluated if e["eligible"]]
    for i, a in enumerate(eligible_items):
        wins = 0
        for j, b in enumerate(eligible_items):
            if i == j:
                continue
            a_pts = sum(1 for k in DEFAULT_SCORING_WEIGHTS if a["dimensions"][k] > b["dimensions"][k])
            b_pts = sum(1 for k in DEFAULT_SCORING_WEIGHTS if b["dimensions"][k] > a["dimensions"][k])
            if a_pts > b_pts:
                wins += 1
        a["tournament_wins"] = wins

    evaluated.sort(
        key=lambda e: (
            0 if e["eligible"] else 1,
            -e["score"],
            -e["tournament_wins"],
            -e["dimensions"]["probability_of_resolving"],
            -e["dimensions"]["reversibility"],
            -e["dimensions"]["execution_feasibility"],
            e["option_id"],
        )
    )
    return evaluated


class CorrectiveLedger:
    """Durable SQLite WAL ledger for corrective state machines, fenced leases, failed hypotheses, and evidence."""

    def __init__(
        self,
        db_path: str | Path,
        *,
        shared_conn: sqlite3.Connection | None = None,
        shared_lock: threading.RLock | None = None,
    ) -> None:
        self.db_path = str(db_path)
        self._is_memory = self.db_path == ":memory:"
        self._lock = shared_lock or threading.RLock()
        self._shared_conn = shared_conn
        self._owns_shared_conn = shared_conn is None
        if not self._is_memory and self._shared_conn is None:
            Path(self.db_path).parent.mkdir(parents=True, exist_ok=True)
        self._init_schema()

    @contextlib.contextmanager
    def _conn(self, *, immediate: bool = False) -> Iterator[sqlite3.Connection]:
        if self._shared_conn is not None or self._is_memory:
            with self._lock:
                if self._shared_conn is None:
                    self._shared_conn = sqlite3.connect(":memory:", check_same_thread=False, isolation_level=None)
                    self._shared_conn.row_factory = sqlite3.Row
                    self._shared_conn.execute("PRAGMA foreign_keys=ON")
                conn = self._shared_conn
                if immediate:
                    if conn.in_transaction:
                        conn.commit()
                    conn.execute("BEGIN IMMEDIATE")
                try:
                    yield conn
                    if immediate and conn.in_transaction:
                        conn.execute("COMMIT")
                except Exception:
                    if immediate and conn.in_transaction:
                        conn.execute("ROLLBACK")
                    raise
        else:
            conn = sqlite3.connect(self.db_path, timeout=30.0, isolation_level=None)
            conn.row_factory = sqlite3.Row
            # Always configure busy_timeout BEFORE journal_mode=WAL so lock contention waits instead of failing fast.
            conn.execute("PRAGMA busy_timeout=10000")
            conn.execute("PRAGMA journal_mode=WAL")
            conn.execute("PRAGMA synchronous=NORMAL")
            conn.execute("PRAGMA foreign_keys=ON")
            try:
                if immediate:
                    conn.execute("BEGIN IMMEDIATE")
                yield conn
                if immediate and conn.in_transaction:
                    conn.execute("COMMIT")
            except Exception:
                if immediate and conn.in_transaction:
                    conn.execute("ROLLBACK")
                raise
            finally:
                conn.close()

    def close(self) -> None:
        if self._owns_shared_conn and self._shared_conn is not None:
            with self._lock:
                self._shared_conn.close()
                self._shared_conn = None

    def _init_schema(self) -> None:
        with self._conn() as conn:
            conn.executescript(
                """
                CREATE TABLE IF NOT EXISTS corrective_iterations (
                    iteration_id TEXT PRIMARY KEY,
                    task_id TEXT NOT NULL,
                    project TEXT NOT NULL,
                    task_kind TEXT NOT NULL DEFAULT 'engineering',
                    state TEXT NOT NULL,
                    failure_fingerprint TEXT NOT NULL,
                    failure_summary TEXT NOT NULL,
                    root_cause_hypotheses_json TEXT NOT NULL DEFAULT '[]',
                    options_json TEXT NOT NULL DEFAULT '[]',
                    ranked_options_json TEXT NOT NULL DEFAULT '[]',
                    selected_option_id TEXT NOT NULL DEFAULT '',
                    execution_evidence_json TEXT NOT NULL DEFAULT '{}',
                    test_evidence_json TEXT NOT NULL DEFAULT '{}',
                    review_evidence_json TEXT NOT NULL DEFAULT '{}',
                    commit_sha TEXT NOT NULL DEFAULT '',
                    ci_status TEXT NOT NULL DEFAULT 'pending',
                    failed_approaches_json TEXT NOT NULL DEFAULT '[]',
                    corrective_handoff TEXT NOT NULL DEFAULT '',
                    retry_count INTEGER NOT NULL DEFAULT 0,
                    human_intervention_required INTEGER NOT NULL DEFAULT 0,
                    blocker_evidence_json TEXT NOT NULL DEFAULT '{}',
                    manifest_sha256 TEXT NOT NULL DEFAULT '',
                    created_at TEXT NOT NULL,
                    updated_at TEXT NOT NULL
                );
                CREATE INDEX IF NOT EXISTS idx_ci_project_created ON corrective_iterations(project, created_at DESC);
                CREATE INDEX IF NOT EXISTS idx_ci_task_state ON corrective_iterations(task_id, state);

                CREATE TABLE IF NOT EXISTS corrective_transitions (
                    seq INTEGER PRIMARY KEY AUTOINCREMENT,
                    iteration_id TEXT NOT NULL,
                    from_state TEXT NOT NULL,
                    to_state TEXT NOT NULL,
                    actor TEXT NOT NULL,
                    reason TEXT NOT NULL,
                    ts TEXT NOT NULL,
                    FOREIGN KEY(iteration_id) REFERENCES corrective_iterations(iteration_id) ON DELETE CASCADE
                );
                CREATE INDEX IF NOT EXISTS idx_ct_iter ON corrective_transitions(iteration_id, seq ASC);

                CREATE TABLE IF NOT EXISTS corrective_leases (
                    task_id TEXT PRIMARY KEY,
                    owner_id TEXT NOT NULL,
                    epoch INTEGER NOT NULL,
                    heartbeat_at REAL NOT NULL,
                    expires_at REAL NOT NULL
                );

                CREATE TABLE IF NOT EXISTS failed_approaches (
                    id INTEGER PRIMARY KEY AUTOINCREMENT,
                    task_id TEXT NOT NULL,
                    iteration_id TEXT NOT NULL,
                    option_id TEXT NOT NULL,
                    hypothesis_fingerprint TEXT NOT NULL,
                    reason TEXT NOT NULL,
                    recorded_at TEXT NOT NULL
                );
                CREATE INDEX IF NOT EXISTS idx_fa_task ON failed_approaches(task_id);
                """
            )

    def create_iteration(
        self,
        *,
        task_id: str,
        project: str,
        failure_summary: str,
        failure_fingerprint: str,
        task_kind: str = "engineering",
    ) -> str:
        iteration_id = f"cor-{utc_now_iso().replace(':', '').replace('-', '')}-{uuid.uuid4().hex[:8]}"
        now = utc_now_iso()
        with self._conn(immediate=True) as conn:
            conn.execute(
                """
                INSERT INTO corrective_iterations(
                    iteration_id, task_id, project, task_kind, state, failure_fingerprint,
                    failure_summary, created_at, updated_at
                ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?)
                """,
                (
                    iteration_id,
                    task_id,
                    project,
                    task_kind,
                    CorrectiveState.DETECTED.value,
                    failure_fingerprint,
                    bound_text(redact_text(failure_summary), 1000),
                    now,
                    now,
                ),
            )
            conn.execute(
                "INSERT INTO corrective_transitions(iteration_id, from_state, to_state, actor, reason, ts) VALUES (?, ?, ?, ?, ?, ?)",
                (iteration_id, "", CorrectiveState.DETECTED.value, "hermes", "failure detected", now),
            )
        return iteration_id

    def get_iteration(self, iteration_id: str) -> dict[str, Any]:
        with self._conn() as conn:
            row = conn.execute("SELECT * FROM corrective_iterations WHERE iteration_id=?", (iteration_id,)).fetchone()
        if not row:
            raise KeyError(f"Unknown iteration_id: {iteration_id}")
        return {
            **dict(row),
            "human_intervention_required": bool(row["human_intervention_required"]),
            "root_cause_hypotheses": json.loads(row["root_cause_hypotheses_json"] or "[]"),
            "options": json.loads(row["options_json"] or "[]"),
            "ranked_options": json.loads(row["ranked_options_json"] or "[]"),
            "execution_evidence": json.loads(row["execution_evidence_json"] or "{}"),
            "test_evidence": json.loads(row["test_evidence_json"] or "{}"),
            "review_evidence": json.loads(row["review_evidence_json"] or "{}"),
            "failed_approaches": json.loads(row["failed_approaches_json"] or "[]"),
            "blocker_evidence": json.loads(row["blocker_evidence_json"] or "{}"),
        }

    @staticmethod
    def _verify_fenced_lease(
        conn: sqlite3.Connection,
        *,
        lease_task_id: str | None,
        lease_owner: str | None,
        lease_epoch: int | None,
        now_epoch: float,
    ) -> None:
        if lease_task_id is None and lease_owner is None and lease_epoch is None:
            return
        if lease_task_id is None or lease_owner is None or lease_epoch is None:
            raise LeaseLostError("Incomplete fenced lease tuple supplied")
        lrow = conn.execute(
            "SELECT owner_id, epoch, expires_at FROM corrective_leases WHERE task_id=?",
            (lease_task_id,),
        ).fetchone()
        if (
            lrow is None
            or lrow["owner_id"] != lease_owner
            or int(lrow["epoch"]) != int(lease_epoch)
            or float(lrow["expires_at"]) <= now_epoch
        ):
            raise LeaseLostError(f"Worker '{lease_owner}' lost fenced lease epoch {lease_epoch} for '{lease_task_id}'")

    def transition(
        self,
        iteration_id: str,
        to_state: CorrectiveState,
        *,
        actor: str,
        reason: str,
        updates: dict[str, Any] | None = None,
        failed_approach_entry: dict[str, str] | None = None,
        lease_task_id: str | None = None,
        lease_owner: str | None = None,
        lease_epoch: int | None = None,
        now_ts: float | None = None,
    ) -> None:
        now = utc_now_iso()
        now_epoch = float(time.time() if now_ts is None else now_ts)
        with self._conn(immediate=True) as conn:
            self._verify_fenced_lease(
                conn,
                lease_task_id=lease_task_id,
                lease_owner=lease_owner,
                lease_epoch=lease_epoch,
                now_epoch=now_epoch,
            )

            row = conn.execute("SELECT state FROM corrective_iterations WHERE iteration_id=?", (iteration_id,)).fetchone()
            if not row:
                raise KeyError(f"Unknown iteration_id: {iteration_id}")
            current = CorrectiveState(row["state"])
            allowed = ALLOWED_TRANSITIONS[current]
            if to_state not in allowed:
                raise InvalidTransitionError(
                    f"Forbidden state transition {current.value} -> {to_state.value} "
                    f"(allowed: {sorted(s.value for s in allowed)})"
                )
            set_clauses = ["state=?", "updated_at=?"]
            params: list[Any] = [to_state.value, now]
            json_cols = {
                "root_cause_hypotheses": "root_cause_hypotheses_json",
                "options": "options_json",
                "ranked_options": "ranked_options_json",
                "execution_evidence": "execution_evidence_json",
                "test_evidence": "test_evidence_json",
                "review_evidence": "review_evidence_json",
                "failed_approaches": "failed_approaches_json",
                "blocker_evidence": "blocker_evidence_json",
            }
            for k, v in (updates or {}).items():
                if k not in _ALLOWED_UPDATE_COLS:
                    raise ValueError(f"Unknown corrective_iterations update column: {k}")
                if k in json_cols:
                    set_clauses.append(f"{json_cols[k]}=?")
                    params.append(canonical_json(redact_structure(v, strip_sensitive_keys=True, max_str_chars=2000)))
                elif k == "human_intervention_required":
                    set_clauses.append("human_intervention_required=?")
                    params.append(int(bool(v)))
                else:
                    set_clauses.append(f"{k}=?")
                    params.append(bound_text(redact_text(v), 1000) if isinstance(v, str) else v)
            params.append(iteration_id)
            conn.execute(f"UPDATE corrective_iterations SET {', '.join(set_clauses)} WHERE iteration_id=?", params)
            conn.execute(
                "INSERT INTO corrective_transitions(iteration_id, from_state, to_state, actor, reason, ts) VALUES (?, ?, ?, ?, ?, ?)",
                (iteration_id, current.value, to_state.value, actor, bound_text(redact_text(reason), 500), now),
            )
            if failed_approach_entry is not None:
                conn.execute(
                    "INSERT INTO failed_approaches(task_id, iteration_id, option_id, hypothesis_fingerprint, reason, recorded_at) "
                    "VALUES (?, ?, ?, ?, ?, ?)",
                    (
                        failed_approach_entry["task_id"],
                        iteration_id,
                        failed_approach_entry["option_id"],
                        failed_approach_entry["hypothesis_fingerprint"],
                        bound_text(redact_text(failed_approach_entry["reason"]), 500),
                        now,
                    ),
                )

    def list_transitions(self, iteration_id: str) -> list[dict[str, Any]]:
        with self._conn() as conn:
            rows = conn.execute(
                "SELECT from_state, to_state, actor, reason, ts FROM corrective_transitions WHERE iteration_id=? ORDER BY seq ASC",
                (iteration_id,),
            ).fetchall()
        return [dict(r) for r in rows]

    def record_failed_approach(
        self,
        *,
        task_id: str,
        iteration_id: str,
        option_id: str,
        hypothesis_fingerprint: str,
        reason: str,
        lease_task_id: str | None = None,
        lease_owner: str | None = None,
        lease_epoch: int | None = None,
        now_ts: float | None = None,
    ) -> None:
        now_epoch = float(time.time() if now_ts is None else now_ts)
        with self._conn(immediate=True) as conn:
            self._verify_fenced_lease(
                conn,
                lease_task_id=lease_task_id,
                lease_owner=lease_owner,
                lease_epoch=lease_epoch,
                now_epoch=now_epoch,
            )
            conn.execute(
                "INSERT INTO failed_approaches(task_id, iteration_id, option_id, hypothesis_fingerprint, reason, recorded_at) "
                "VALUES (?, ?, ?, ?, ?, ?)",
                (task_id, iteration_id, option_id, hypothesis_fingerprint, bound_text(redact_text(reason), 500), utc_now_iso()),
            )

    def list_failed_approaches(self, task_id: str) -> list[dict[str, Any]]:
        with self._conn() as conn:
            rows = conn.execute(
                "SELECT task_id, iteration_id, option_id, hypothesis_fingerprint, reason, recorded_at "
                "FROM failed_approaches WHERE task_id=? ORDER BY id ASC",
                (task_id,),
            ).fetchall()
        return [dict(r) for r in rows]

    def acquire_lease(
        self,
        task_id: str,
        owner_id: str,
        *,
        ttl_seconds: float = 180.0,
        now_ts: float | None = None,
    ) -> tuple[bool, int]:
        now = float(time.time() if now_ts is None else now_ts)
        expires = now + max(0.05, float(ttl_seconds))
        with self._conn(immediate=True) as conn:
            row = conn.execute("SELECT owner_id, epoch, expires_at FROM corrective_leases WHERE task_id=?", (task_id,)).fetchone()
            if row is None:
                conn.execute(
                    "INSERT INTO corrective_leases(task_id, owner_id, epoch, heartbeat_at, expires_at) VALUES (?, ?, 1, ?, ?)",
                    (task_id, owner_id, now, expires),
                )
                return True, 1
            if float(row["expires_at"]) <= now:
                new_epoch = int(row["epoch"]) + 1
                conn.execute(
                    "UPDATE corrective_leases SET owner_id=?, epoch=?, heartbeat_at=?, expires_at=? WHERE task_id=?",
                    (owner_id, new_epoch, now, expires, task_id),
                )
                return True, new_epoch
            return False, int(row["epoch"])

    def heartbeat_lease(
        self,
        task_id: str,
        owner_id: str,
        epoch: int,
        *,
        ttl_seconds: float = 180.0,
        now_ts: float | None = None,
    ) -> bool:
        now = float(time.time() if now_ts is None else now_ts)
        expires = now + max(0.05, float(ttl_seconds))
        with self._conn(immediate=True) as conn:
            cur = conn.execute(
                "UPDATE corrective_leases SET heartbeat_at=?, expires_at=? WHERE task_id=? AND owner_id=? AND epoch=? AND expires_at > ?",
                (now, expires, task_id, owner_id, epoch, now),
            )
            return cur.rowcount == 1

    def release_lease(self, task_id: str, owner_id: str, epoch: int) -> None:
        with self._conn(immediate=True) as conn:
            conn.execute(
                "DELETE FROM corrective_leases WHERE task_id=? AND owner_id=? AND epoch=?",
                (task_id, owner_id, epoch),
            )

    def recent_project_iterations(self, project: str, limit: int = 5, *, terminal_only: bool = False) -> list[dict[str, Any]]:
        with self._conn() as conn:
            if terminal_only:
                rows = conn.execute(
                    "SELECT iteration_id, task_id, task_kind, state, created_at FROM corrective_iterations "
                    "WHERE project=? AND state IN ('checkpointed', 'escalated') ORDER BY rowid DESC LIMIT ?",
                    (project, limit),
                ).fetchall()
            else:
                rows = conn.execute(
                    "SELECT iteration_id, task_id, task_kind, state, created_at FROM corrective_iterations "
                    "WHERE project=? ORDER BY rowid DESC LIMIT ?",
                    (project, limit),
                ).fetchall()
        return [dict(r) for r in rows]

    def recover_interrupted(self, *, now_ts: float | None = None) -> list[dict[str, Any]]:
        """Atomically reclaim expired/orphaned non-terminal iterations without fabricating intermediate states."""
        now = float(time.time() if now_ts is None else now_ts)
        now_iso = utc_now_iso()
        recovered: list[dict[str, Any]] = []
        with self._conn(immediate=True) as conn:
            live_leased = {
                r["task_id"]
                for r in conn.execute("SELECT task_id FROM corrective_leases WHERE expires_at > ?", (now,)).fetchall()
            }
            stale_leases = conn.execute(
                "SELECT task_id, epoch FROM corrective_leases WHERE expires_at <= ?", (now,)
            ).fetchall()
            for r in stale_leases:
                conn.execute("DELETE FROM corrective_leases WHERE task_id=? AND epoch=?", (r["task_id"], r["epoch"]))

            active = conn.execute(
                "SELECT iteration_id, task_id, project, state FROM corrective_iterations "
                "WHERE state NOT IN ('checkpointed', 'escalated')"
            ).fetchall()
            for row in active:
                if row["task_id"] in live_leased:
                    continue
                it_id = row["iteration_id"]
                prev_state = row["state"]
                handoff = "Process interrupted; resume from persisted failed_approaches with new eligible option."
                cur = conn.execute(
                    "UPDATE corrective_iterations SET state=?, human_intervention_required=1, corrective_handoff=?, updated_at=? "
                    "WHERE iteration_id=? AND state=?",
                    (CorrectiveState.ESCALATED.value, handoff, now_iso, it_id, prev_state),
                )
                if cur.rowcount == 1:
                    conn.execute(
                        "INSERT INTO corrective_transitions(iteration_id, from_state, to_state, actor, reason, ts) "
                        "VALUES (?, ?, ?, ?, ?, ?)",
                        (it_id, prev_state, CorrectiveState.ESCALATED.value, "watchdog", "interrupted recovery (no active lease)", now_iso),
                    )
                    recovered.append(
                        {
                            "task_id": row["task_id"],
                            "project": row["project"],
                            "iteration_id": it_id,
                            "previous_state": prev_state,
                        }
                    )
        return recovered


class CorrectiveExecutionEngine:
    """Programmatically enforces 3-option generation, scoring, execution, verification, and checkpointing."""

    def __init__(
        self,
        *,
        store: HermesStore,
        evidence_root: str | Path,
        policy_engine: PolicyEngine | None = None,
        allowed_roots: list[str | Path] | None = None,
        run_ledger_path: str | Path | None = None,
        lease_ttl_seconds: float = 180.0,
        weights: dict[str, float] | None = None,
        device_id: str = "mac-studio",
    ) -> None:
        self.store = store
        is_memory = str(store.db_path) == ":memory:"
        self.ledger = CorrectiveLedger(
            store.db_path,
            shared_conn=store._conn if is_memory else None,
            shared_lock=store._lock if is_memory else None,
        )
        self.evidence_root = Path(evidence_root)
        self.evidence_root.mkdir(parents=True, exist_ok=True)
        self.policy_engine = policy_engine
        self.allowed_roots = allowed_roots if allowed_roots is not None else (policy_engine.allowed_roots if policy_engine is not None else None)
        self.run_ledger_path = Path(run_ledger_path) if run_ledger_path is not None else None
        self.lease_ttl_seconds = float(lease_ttl_seconds)
        self.weights = weights or DEFAULT_SCORING_WEIGHTS
        self.device_id = device_id

    def close(self) -> None:
        self.ledger.close()

    def requires_infrastructure_recovery(self, project: str) -> bool:
        """After two consecutive terminal incomplete iterations, prioritize infrastructure recovery over discretionary work."""
        recent = self.ledger.recent_project_iterations(project, limit=2, terminal_only=True)
        if len(recent) < 2:
            return False
        return all(r["state"] != CorrectiveState.CHECKPOINTED.value for r in recent)

    def recover_interrupted(self, *, now_ts: float | None = None) -> list[dict[str, Any]]:
        recovered = self.ledger.recover_interrupted(now_ts=now_ts)
        for item in recovered:
            self._record_run_outcome(
                project=item["project"],
                iteration_id=item["iteration_id"],
                started_at=dt.datetime.now(dt.timezone.utc),
                outcome="failed",
                evidence=f"interrupted recovery from state {item['previous_state']}",
            )
            self.store.append_audit(
                event_type="corrective_interrupted_recovered",
                actor="watchdog",
                project=item["project"],
                job_id=item["task_id"],
                details=item,
            )
        return recovered

    def _record_run_outcome(
        self,
        *,
        project: str,
        iteration_id: str,
        started_at: dt.datetime,
        outcome: str,
        evidence: str,
    ) -> None:
        if self.run_ledger_path is None:
            return
        record_assurance_run(
            self.run_ledger_path,
            workstream=project,
            run_id=iteration_id,
            started_at=started_at,
            outcome=outcome,
            evidence=redact_text(evidence),
        )

    def _start_lease_heartbeat(
        self,
        task_id: str,
        worker_id: str,
        epoch: int,
        lost_event: threading.Event,
    ) -> tuple[threading.Event, threading.Thread]:
        stop_ev = threading.Event()
        interval = max(0.05, self.lease_ttl_seconds / 3.0)

        def _beat() -> None:
            while not stop_ev.wait(interval):
                if not self.ledger.heartbeat_lease(task_id, worker_id, epoch, ttl_seconds=self.lease_ttl_seconds):
                    lost_event.set()
                    return

        t = threading.Thread(target=_beat, daemon=True, name=f"hermes-lease-{task_id[:12]}")
        t.start()
        return stop_ev, t

    def run_iteration(
        self,
        *,
        task_id: str,
        project: str,
        failure_summary: str,
        options: list[CorrectiveOption],
        execute_fn: Callable[[CorrectiveOption, int], ExecutionEvidence],
        test_fn: Callable[[CorrectiveOption, ExecutionEvidence], TestVerificationEvidence],
        review_fn: Callable[[CorrectiveOption, ExecutionEvidence, TestVerificationEvidence], IndependentReviewEvidence],
        task_kind: str = "engineering",
        worker_id: str = "hermes-worker",
        max_retries: int = 2,
        human_approved_options: set[str] | None = None,
        sensitive: bool = True,
        ci_status: str = "pending",
        auto_heartbeat: bool = True,
    ) -> CorrectiveIterationResult:
        """Drive one complete corrective iteration; never stops after merely proposing options."""
        distinct, distinct_reason = are_options_materially_distinct(options)
        if not distinct:
            raise StagnationError(distinct_reason)

        if task_kind != "infrastructure_recovery" and self.requires_infrastructure_recovery(project):
            return CorrectiveIterationResult(
                iteration_id="",
                task_id=task_id,
                project=project,
                status="deferred_for_infra_recovery",
                final_state=CorrectiveState.BLOCKED,
                error="Two consecutive incomplete iterations detected; prioritize infrastructure_recovery first.",
            )

        acquired, epoch = self.ledger.acquire_lease(task_id, worker_id, ttl_seconds=self.lease_ttl_seconds)
        if not acquired:
            return CorrectiveIterationResult(
                iteration_id="",
                task_id=task_id,
                project=project,
                status="already_leased",
                final_state=CorrectiveState.DETECTED,
                error=f"Task '{task_id}' already leased by another worker (epoch {epoch})",
            )

        started_at = dt.datetime.now(dt.timezone.utc)
        lost_event = threading.Event()
        stop_hb: threading.Event | None = None
        hb_thread: threading.Thread | None = None
        if auto_heartbeat:
            stop_hb, hb_thread = self._start_lease_heartbeat(task_id, worker_id, epoch, lost_event)

        iteration_id = ""
        lease_kw = {"lease_task_id": task_id, "lease_owner": worker_id, "lease_epoch": epoch}
        try:
            fp = compute_failure_fingerprint(failure_summary)
            iteration_id = self.ledger.create_iteration(
                task_id=task_id,
                project=project,
                failure_summary=failure_summary,
                failure_fingerprint=fp,
                task_kind=task_kind,
            )
            option_map: dict[str, CorrectiveOption] = {o.option_id: o for o in options}

            # Bind blind proposal commitments via EACSession and verify commitment hashes before execution.
            eac_proposals = EACSession(task_id=task_id, project=project, sensitive=sensitive)
            for opt in options:
                prop = eac_proposals.submit_blind_proposal(
                    author_agent=opt.author_agent or "hermes",
                    summary=opt.root_cause_hypothesis,
                    plan="; ".join(opt.implementation_steps),
                )
                opt.blind_commitment = prop.blind_commitment
            eac_proposals.reveal()

            self.ledger.transition(
                iteration_id,
                CorrectiveState.PROPOSED,
                actor="hermes",
                reason=f"recorded {len(options)} materially distinct blind options",
                updates={
                    "root_cause_hypotheses": [o.root_cause_hypothesis for o in options],
                    "options": [o.to_dict() for o in options],
                },
                **lease_kw,
            )

            prior_failed = self.ledger.list_failed_approaches(task_id)
            failed_fps = {f["hypothesis_fingerprint"] for f in prior_failed}
            ranked = score_and_rank_options(
                options,
                policy_engine=self.policy_engine,
                allowed_roots=self.allowed_roots,
                failed_fingerprints=failed_fps,
                human_approved_options=human_approved_options,
                weights=self.weights,
                project=project,
                device=self.device_id,
            )
            self.ledger.transition(
                iteration_id,
                CorrectiveState.RANKED,
                actor="hermes",
                reason="deterministic eligibility gates and scoring applied",
                updates={"ranked_options": ranked, "failed_approaches": prior_failed},
                **lease_kw,
            )

            eligible_queue = [r for r in ranked if r["eligible"]]
            blocker_evidence: dict[str, str] = {}
            for r in ranked:
                if not r["eligible"]:
                    reason_text = r["external_blocker"] or "; ".join(r["rejection_reasons"]) or "ineligible"
                    blocker_evidence[r["option_id"]] = redact_text(reason_text)

            if not eligible_queue:
                self.ledger.transition(
                    iteration_id,
                    CorrectiveState.BLOCKED,
                    actor="hermes",
                    reason="no eligible authorized option available",
                    updates={
                        "blocker_evidence": blocker_evidence,
                        "human_intervention_required": True,
                        "corrective_handoff": "Resolve documented external blockers for all three options.",
                    },
                    **lease_kw,
                )
                self.ledger.transition(
                    iteration_id,
                    CorrectiveState.ESCALATED,
                    actor="hermes",
                    reason="all three options blocked with explicit evidence",
                    **lease_kw,
                )
                self.store.append_audit(
                    event_type="corrective_escalated",
                    actor="hermes",
                    project=project,
                    job_id=task_id,
                    details={"iteration_id": iteration_id, "blocker_evidence": blocker_evidence},
                )
                self._record_run_outcome(
                    project=project,
                    iteration_id=iteration_id,
                    started_at=started_at,
                    outcome="failed",
                    evidence=f"escalated: {canonical_json(blocker_evidence)}",
                )
                return CorrectiveIterationResult(
                    iteration_id=iteration_id,
                    task_id=task_id,
                    project=project,
                    status="escalated",
                    final_state=CorrectiveState.ESCALATED,
                    execution_attempts=0,
                    retry_count=0,
                    blocker_evidence=blocker_evidence,
                    ranked_options=ranked,
                    error="No eligible option could be executed",
                )

            selected = eligible_queue[0]
            self.ledger.transition(
                iteration_id,
                CorrectiveState.SELECTED,
                actor="hermes",
                reason=f"selected highest-ranked option {selected['option_id']} (score {selected['score']})",
                updates={"selected_option_id": selected["option_id"]},
                **lease_kw,
            )

            retry_count = 0
            execution_attempts = 0
            last_error = ""
            attempt_queue = list(eligible_queue)
            session_failed: list[dict[str, Any]] = list(prior_failed)

            while attempt_queue:
                if lost_event.is_set() or (
                    auto_heartbeat
                    and not self.ledger.heartbeat_lease(task_id, worker_id, epoch, ttl_seconds=self.lease_ttl_seconds)
                ):
                    raise LeaseLostError(f"Worker '{worker_id}' lost lease epoch {epoch} for '{task_id}'")
                candidate_meta = attempt_queue.pop(0)
                opt = option_map[candidate_meta["option_id"]]
                self.ledger.transition(
                    iteration_id,
                    CorrectiveState.EXECUTING,
                    actor=opt.author_agent,
                    reason=f"executing option {opt.option_id} (attempt {execution_attempts + 1})",
                    updates={"selected_option_id": opt.option_id, "retry_count": retry_count},
                    **lease_kw,
                )
                execution_attempts += 1

                # 1. Execute
                transient_error = False
                try:
                    ev = execute_fn(opt, execution_attempts)
                except Exception as exc:
                    transient_error = type(exc).__name__ in _TRANSIENT_EXC_NAMES
                    last_error = redact_text(f"execution raised {type(exc).__name__}: {exc}")
                    ev_ok = False
                    ev = ExecutionEvidence([], 1, last_error, [])
                else:
                    ev_ok, ev_reason = ev.validate()
                    if not ev_ok:
                        last_error = redact_text(ev_reason)

                if lost_event.is_set():
                    raise LeaseLostError(f"Worker '{worker_id}' lost lease during execution for '{task_id}'")

                if not ev_ok:
                    self._record_attempt_failure(
                        iteration_id,
                        task_id,
                        opt,
                        candidate_meta["hypothesis_fingerprint"],
                        last_error,
                        session_failed,
                        blocker_evidence,
                        lease_kw=lease_kw,
                        persist_failed_hypothesis=not transient_error,
                    )
                    next_ok = self._advance_or_block(iteration_id, project, task_id, attempt_queue, retry_count, max_retries, blocker_evidence, last_error, lease_kw=lease_kw)
                    if not next_ok:
                        break
                    retry_count += 1
                    continue

                # 2. Test
                self.ledger.transition(
                    iteration_id,
                    CorrectiveState.TESTING,
                    actor="hermes",
                    reason="execution evidence validated; running tests",
                    updates={"execution_evidence": ev.sanitized(), "commit_sha": ev.commit_sha},
                    **lease_kw,
                )
                transient_error = False
                try:
                    tv = test_fn(opt, ev)
                except Exception as exc:
                    transient_error = type(exc).__name__ in _TRANSIENT_EXC_NAMES
                    last_error = redact_text(f"testing raised {type(exc).__name__}: {exc}")
                    tv_ok = False
                    tv = TestVerificationEvidence("unknown", 1, last_error, 0)
                else:
                    tv_ok, tv_reason = tv.validate()
                    if not tv_ok:
                        last_error = redact_text(tv_reason)

                if lost_event.is_set():
                    raise LeaseLostError(f"Worker '{worker_id}' lost lease during testing for '{task_id}'")

                if not tv_ok:
                    self._record_attempt_failure(
                        iteration_id,
                        task_id,
                        opt,
                        candidate_meta["hypothesis_fingerprint"],
                        last_error,
                        session_failed,
                        blocker_evidence,
                        lease_kw=lease_kw,
                        persist_failed_hypothesis=not transient_error,
                    )
                    next_ok = self._advance_or_block(iteration_id, project, task_id, attempt_queue, retry_count, max_retries, blocker_evidence, last_error, lease_kw=lease_kw)
                    if not next_ok:
                        break
                    retry_count += 1
                    continue

                # 3. Independent Review
                self.ledger.transition(
                    iteration_id,
                    CorrectiveState.REVIEWING,
                    actor="hermes",
                    reason="test evidence validated; running independent review",
                    updates={"test_evidence": tv.sanitized()},
                    **lease_kw,
                )
                transient_error = False
                try:
                    rv = review_fn(opt, ev, tv)
                except Exception as exc:
                    transient_error = type(exc).__name__ in _TRANSIENT_EXC_NAMES
                    last_error = redact_text(f"review raised {type(exc).__name__}: {exc}")
                    rv_ok = False
                    rv = IndependentReviewEvidence("unknown", False, last_error)
                else:
                    rv_ok, rv_reason = rv.validate(implementer_agent=opt.author_agent, expected_sha=ev.commit_sha)
                    if not rv_ok:
                        last_error = redact_text(rv_reason)

                if lost_event.is_set():
                    raise LeaseLostError(f"Worker '{worker_id}' lost lease during review for '{task_id}'")

                if not rv_ok:
                    self._record_attempt_failure(
                        iteration_id,
                        task_id,
                        opt,
                        candidate_meta["hypothesis_fingerprint"],
                        last_error,
                        session_failed,
                        blocker_evidence,
                        lease_kw=lease_kw,
                        persist_failed_hypothesis=not transient_error,
                    )
                    next_ok = self._advance_or_block(iteration_id, project, task_id, attempt_queue, retry_count, max_retries, blocker_evidence, last_error, lease_kw=lease_kw)
                    if not next_ok:
                        break
                    retry_count += 1
                    continue

                # 4. Anchor via EACSession deterministic decision gate
                eac = EACSession(task_id=task_id, project=project, sensitive=sensitive)
                prop = eac.submit_blind_proposal(
                    author_agent=opt.author_agent,
                    summary=opt.root_cause_hypothesis,
                    plan="; ".join(opt.implementation_steps),
                    evidence=[
                        EvidenceRecord(
                            command=tv.command,
                            exit_code=tv.exit_code,
                            output=tv.output,
                            checks_passed=True,
                            commit_sha=ev.commit_sha,
                            diff_summary=ev.diff_summary or ", ".join(ev.source_changes),
                        )
                    ],
                )
                if opt.blind_commitment and prop.blind_commitment != opt.blind_commitment:
                    last_error = redact_text("EAC blind commitment mismatch between proposal and verification")
                    self._record_attempt_failure(
                        iteration_id,
                        task_id,
                        opt,
                        candidate_meta["hypothesis_fingerprint"],
                        last_error,
                        session_failed,
                        blocker_evidence,
                        lease_kw=lease_kw,
                    )
                    next_ok = self._advance_or_block(iteration_id, project, task_id, attempt_queue, retry_count, max_retries, blocker_evidence, last_error, lease_kw=lease_kw)
                    if not next_ok:
                        break
                    retry_count += 1
                    continue
                eac.reveal()
                eac.submit_challenge(
                    challenger_agent=rv.reviewer_agent,
                    proposal_id=prop.proposal_id,
                    verdict="support",
                    findings=[rv.notes],
                )
                eac_decision = eac.decide(prop.proposal_id)
                if eac_decision["errors"]:
                    last_error = redact_text(f"EAC rejected: {', '.join(eac_decision['errors'])}")
                    self._record_attempt_failure(
                        iteration_id,
                        task_id,
                        opt,
                        candidate_meta["hypothesis_fingerprint"],
                        last_error,
                        session_failed,
                        blocker_evidence,
                        lease_kw=lease_kw,
                    )
                    next_ok = self._advance_or_block(iteration_id, project, task_id, attempt_queue, retry_count, max_retries, blocker_evidence, last_error, lease_kw=lease_kw)
                    if not next_ok:
                        break
                    retry_count += 1
                    continue

                # 5. Verified -> Checkpoint with immutable SHA-256 manifest (fenced by lease epoch!)
                self.ledger.transition(
                    iteration_id,
                    CorrectiveState.VERIFIED,
                    actor=rv.reviewer_agent,
                    reason="execution, test, independent review, and EAC checks verified",
                    updates={"review_evidence": rv.sanitized(), "ci_status": ci_status},
                    **lease_kw,
                )
                ev_dir = self.evidence_root / iteration_id
                ev_dir.mkdir(parents=True, exist_ok=True)
                summary_payload = redact_structure(
                    {
                        "iteration_id": iteration_id,
                        "task_id": task_id,
                        "project": project,
                        "selected_option_id": opt.option_id,
                        "blind_commitment": opt.blind_commitment,
                        "commit_sha": ev.commit_sha,
                        "ci_status": ci_status,
                        "execution": ev.sanitized(),
                        "test": tv.sanitized(),
                        "review": rv.sanitized(),
                        "eac": eac_decision,
                        "retry_count": retry_count,
                        "verified_at": utc_now_iso(),
                    }
                )
                (ev_dir / "summary.json").write_text(json.dumps(summary_payload, indent=2, sort_keys=True), encoding="utf-8")
                _, manifest_sha = write_manifest(ev_dir, ["summary.json"])
                verify_manifest(ev_dir, expected_manifest_sha256=manifest_sha)

                self.ledger.transition(
                    iteration_id,
                    CorrectiveState.CHECKPOINTED,
                    actor="hermes",
                    reason="verified checkpoint written with SHA-256 manifest",
                    updates={
                        "manifest_sha256": manifest_sha,
                        "corrective_handoff": f"Verified via option {opt.option_id}; resume next backlog item.",
                    },
                    **lease_kw,
                )
                self.store.append_audit(
                    event_type="corrective_checkpoint_verified",
                    actor=rv.reviewer_agent,
                    project=project,
                    job_id=task_id,
                    details={
                        "iteration_id": iteration_id,
                        "option_id": opt.option_id,
                        "retry_count": retry_count,
                        "manifest_sha256": manifest_sha,
                        "commit_sha": ev.commit_sha,
                    },
                )
                self._record_run_outcome(
                    project=project,
                    iteration_id=iteration_id,
                    started_at=started_at,
                    outcome="verified",
                    evidence=f"manifest:{manifest_sha} option:{opt.option_id} commit:{ev.commit_sha}",
                )
                return CorrectiveIterationResult(
                    iteration_id=iteration_id,
                    task_id=task_id,
                    project=project,
                    status="checkpointed",
                    final_state=CorrectiveState.CHECKPOINTED,
                    selected_option_id=opt.option_id,
                    execution_attempts=execution_attempts,
                    retry_count=retry_count,
                    manifest_sha256=manifest_sha,
                    ranked_options=ranked,
                )

            self._record_run_outcome(
                project=project,
                iteration_id=iteration_id,
                started_at=started_at,
                outcome="failed",
                evidence=f"escalated after {execution_attempts} attempt(s): {last_error}",
            )
            return CorrectiveIterationResult(
                iteration_id=iteration_id,
                task_id=task_id,
                project=project,
                status="escalated",
                final_state=CorrectiveState.ESCALATED,
                execution_attempts=execution_attempts,
                retry_count=retry_count,
                blocker_evidence={k: redact_text(v) for k, v in blocker_evidence.items()},
                ranked_options=ranked,
                error=redact_text(last_error),
            )
        except LeaseLostError as exc:
            return CorrectiveIterationResult(
                iteration_id=iteration_id,
                task_id=task_id,
                project=project,
                status="lease_lost",
                final_state=CorrectiveState.FAILED,
                error=redact_text(str(exc)),
            )
        finally:
            if stop_hb is not None:
                stop_hb.set()
            if hb_thread is not None:
                hb_thread.join(timeout=1.0)
            self.ledger.release_lease(task_id, worker_id, epoch)

    def _record_attempt_failure(
        self,
        iteration_id: str,
        task_id: str,
        opt: CorrectiveOption,
        hyp_fp: str,
        reason: str,
        session_failed: list[dict[str, Any]],
        blocker_evidence: dict[str, str],
        *,
        lease_kw: dict[str, Any],
        persist_failed_hypothesis: bool = True,
    ) -> None:
        safe_reason = redact_text(reason)
        next_blocker = dict(blocker_evidence)
        next_blocker[opt.option_id] = safe_reason
        entry = {"option_id": opt.option_id, "hypothesis_fingerprint": hyp_fp, "reason": safe_reason}
        next_failed = list(session_failed)
        next_failed.append(entry)
        failed_row = (
            {
                "task_id": task_id,
                "option_id": opt.option_id,
                "hypothesis_fingerprint": hyp_fp,
                "reason": safe_reason,
            }
            if persist_failed_hypothesis
            else None
        )
        self.ledger.transition(
            iteration_id,
            CorrectiveState.FAILED,
            actor="hermes",
            reason=safe_reason,
            updates={"failed_approaches": next_failed, "blocker_evidence": next_blocker},
            failed_approach_entry=failed_row,
            **lease_kw,
        )
        blocker_evidence[opt.option_id] = safe_reason
        session_failed.append(entry)

    def _advance_or_block(
        self,
        iteration_id: str,
        project: str,
        task_id: str,
        attempt_queue: list[dict[str, Any]],
        retry_count: int,
        max_retries: int,
        blocker_evidence: dict[str, str],
        last_error: str,
        *,
        lease_kw: dict[str, Any],
    ) -> bool:
        if attempt_queue and retry_count < max_retries:
            self.ledger.transition(
                iteration_id,
                CorrectiveState.NEXT_ELIGIBLE_OPTION,
                actor="hermes",
                reason=f"backtracking to next eligible option {attempt_queue[0]['option_id']}",
                updates={"retry_count": retry_count + 1},
                **lease_kw,
            )
            return True
        for unattempted in attempt_queue:
            blocker_evidence.setdefault(unattempted["option_id"], "retry budget exhausted before attempt")
        self.ledger.transition(
            iteration_id,
            CorrectiveState.BLOCKED,
            actor="hermes",
            reason=f"exhausted eligible options or retry budget: {last_error}",
            updates={
                "blocker_evidence": blocker_evidence,
                "human_intervention_required": True,
                "corrective_handoff": f"Escalate with blocker evidence: {last_error}",
            },
            **lease_kw,
        )
        self.ledger.transition(
            iteration_id,
            CorrectiveState.ESCALATED,
            actor="hermes",
            reason="all eligible attempts exhausted",
            **lease_kw,
        )
        self.store.append_audit(
            event_type="corrective_escalated",
            actor="hermes",
            project=project,
            job_id=task_id,
            details={"iteration_id": iteration_id, "blocker_evidence": blocker_evidence, "error": last_error},
        )
        return False
