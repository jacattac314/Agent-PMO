"""EAC (Evidence-Anchored Consensus) governance layer: blind proposals, evidence, independent challenge, deterministic verdict."""

from __future__ import annotations

import hashlib
import uuid
from dataclasses import dataclass, field
from enum import Enum
from typing import Any

from hermes.policy import normalize_agent_family
from hermes.redaction import bound_text, redact_text


class EACVerdict(str, Enum):
    READY_FOR_APPROVAL = "ready_for_operator_approval"
    ACCEPTED_LOW_RISK = "accepted_low_risk"
    REJECTED = "rejected"


@dataclass(frozen=True)
class EvidenceRecord:
    command: str
    exit_code: int
    output: str
    checks_passed: bool
    commit_sha: str = ""
    diff_summary: str = ""

    def sanitized(self) -> dict[str, Any]:
        return {
            "command": redact_text(self.command),
            "exit_code": self.exit_code,
            "output": bound_text(redact_text(self.output), 2000),
            "checks_passed": bool(self.checks_passed),
            "commit_sha": self.commit_sha,
            "diff_summary": bound_text(redact_text(self.diff_summary), 1000),
        }


@dataclass
class Proposal:
    proposal_id: str
    author_agent: str
    summary: str
    plan: str
    evidence: list[EvidenceRecord] = field(default_factory=list)
    blind_commitment: str = ""


@dataclass
class Challenge:
    challenge_id: str
    challenger_agent: str
    proposal_id: str
    verdict: str  # "support" | "challenge" | "reject"
    findings: list[str] = field(default_factory=list)


class EACSession:
    """Enforces blind proposal commitment, evidence anchoring, independent challenge, and deterministic decisions."""

    def __init__(self, *, task_id: str, project: str, sensitive: bool = True) -> None:
        self.task_id = task_id
        self.project = project
        self.sensitive = sensitive
        self._revealed = False
        self._proposals: dict[str, Proposal] = {}
        self._challenges: list[Challenge] = []

    def submit_blind_proposal(
        self,
        *,
        author_agent: str,
        summary: str,
        plan: str,
        evidence: list[EvidenceRecord] | None = None,
    ) -> Proposal:
        if self._revealed:
            raise RuntimeError("Blind proposal window is closed after reveal")
        agent = author_agent.strip().lower()
        if not agent:
            raise ValueError("author_agent is required")
        pid = f"prop-{uuid.uuid4().hex[:10]}"
        commitment = hashlib.sha256(f"{agent}|{summary}|{plan}".encode("utf-8")).hexdigest()
        prop = Proposal(
            proposal_id=pid,
            author_agent=agent,
            summary=redact_text(summary),
            plan=redact_text(plan),
            evidence=list(evidence or []),
            blind_commitment=commitment,
        )
        self._proposals[pid] = prop
        return prop

    def visible_proposals(self, *, requesting_agent: str) -> list[Proposal]:
        """During blind phase, an agent may only see its own proposal; after reveal, all proposals are visible."""
        if not self._revealed:
            req = requesting_agent.strip().lower()
            return [p for p in self._proposals.values() if p.author_agent == req]
        return list(self._proposals.values())

    def reveal(self) -> list[Proposal]:
        if not self._proposals:
            raise ValueError("Cannot reveal EAC session without at least one proposal")
        self._revealed = True
        return list(self._proposals.values())

    def submit_challenge(
        self,
        *,
        challenger_agent: str,
        proposal_id: str,
        verdict: str,
        findings: list[str] | None = None,
    ) -> Challenge:
        if not self._revealed:
            raise RuntimeError("Challenges are only allowed after blind proposals are revealed")
        if proposal_id not in self._proposals:
            raise KeyError(f"Unknown proposal_id: {proposal_id}")
        challenger = challenger_agent.strip().lower()
        proposal = self._proposals[proposal_id]
        if not challenger or normalize_agent_family(challenger) == normalize_agent_family(proposal.author_agent):
            raise ValueError("Independent challenger must be distinct from the implementing/proposing agent")
        if verdict not in ("support", "challenge", "reject"):
            raise ValueError(f"Unsupported challenge verdict: {verdict}")
        ch = Challenge(
            challenge_id=f"chal-{uuid.uuid4().hex[:10]}",
            challenger_agent=challenger,
            proposal_id=proposal_id,
            verdict=verdict,
            findings=[redact_text(f) for f in (findings or [])],
        )
        self._challenges.append(ch)
        return ch

    def decide(self, proposal_id: str) -> dict[str, Any]:
        """Deterministic decision outside the model; independent review never substitutes for operator approval."""
        if proposal_id not in self._proposals:
            return {"verdict": EACVerdict.REJECTED.value, "errors": ["unknown proposal_id"]}
        prop = self._proposals[proposal_id]
        errors: list[str] = []

        if not self._revealed:
            errors.append("blind phase not revealed")

        # Require actual deterministic check evidence.
        if not prop.evidence:
            errors.append("no anchored execution evidence")
        else:
            passing = [e for e in prop.evidence if e.exit_code == 0 and e.checks_passed and e.output.strip()]
            if not passing:
                errors.append("no passing deterministic check evidence")

        # Require independent review from a distinct agent with no unresolved reject.
        author_family = normalize_agent_family(prop.author_agent)
        related = [
            c
            for c in self._challenges
            if c.proposal_id == proposal_id and normalize_agent_family(c.challenger_agent) != author_family
        ]
        if not related:
            errors.append("independent challenge/review missing")
        if any(c.verdict == "reject" for c in related):
            errors.append("independent challenger rejected proposal")
        if related and not any(c.verdict == "support" for c in related):
            errors.append("no independent support verdict")

        if errors:
            return {
                "verdict": EACVerdict.REJECTED.value,
                "proposal_id": proposal_id,
                "author_agent": prop.author_agent,
                "errors": errors,
                "operator_approval_required": self.sensitive,
            }

        verdict = EACVerdict.READY_FOR_APPROVAL if self.sensitive else EACVerdict.ACCEPTED_LOW_RISK
        return {
            "verdict": verdict.value,
            "proposal_id": proposal_id,
            "author_agent": prop.author_agent,
            "reviewers": sorted({c.challenger_agent for c in related}),
            "evidence": [e.sanitized() for e in prop.evidence],
            "errors": [],
            "operator_approval_required": self.sensitive,
        }
