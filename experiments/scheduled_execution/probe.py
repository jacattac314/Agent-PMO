"""Summarize capability receipts for the isolated scheduled-run experiment.

Receipts must come from an authorized host; this module does not authenticate
claims, dispatch commands, or grant permissions.
"""
from dataclasses import dataclass
from typing import Literal
import re

STAGES = ("repository_read", "python_execution", "repository_write", "commit_readback")
State = Literal["pass", "failed", "missing"]


@dataclass(frozen=True)
class Receipt:
    stage: str
    state: State
    evidence: str


@dataclass(frozen=True)
class Diagnosis:
    passed: bool
    first_blocked_stage: str | None
    reason: str


def exact_head(expected: str, observed: str) -> bool:
    """Reject abbreviated, malformed, or mismatched Git SHA-1 receipts."""
    return bool(re.fullmatch(r"[0-9a-f]{40}", expected) and expected == observed)


def diagnose(receipts: list[Receipt]) -> Diagnosis:
    """Return the first unverified gate, not a causal root-cause finding."""
    indexed: dict[str, Receipt] = {}
    for receipt in receipts:
        if receipt.stage not in STAGES:
            raise ValueError(f"unknown stage: {receipt.stage}")
        if receipt.stage in indexed:
            raise ValueError(f"duplicate stage: {receipt.stage}")
        if not isinstance(receipt.evidence, str):
            raise ValueError("receipt evidence must be a string")
        if receipt.state not in ("pass", "failed", "missing"):
            raise ValueError(f"invalid state: {receipt.state}")
        indexed[receipt.stage] = receipt
    for stage in STAGES:
        receipt = indexed.get(stage)
        if receipt is None or receipt.state == "missing":
            return Diagnosis(False, stage, "no observed receipt")
        if receipt.state == "failed":
            return Diagnosis(False, stage, receipt.evidence.strip() or "no error recorded")
        if not receipt.evidence.strip():
            return Diagnosis(False, stage, "missing evidence for claimed pass")
        if stage == "commit_readback" and not exact_head(indexed["repository_write"].evidence, receipt.evidence):
            return Diagnosis(False, stage, "commit readback must match the full published SHA")
    return Diagnosis(True, None, "all capability receipts present")
