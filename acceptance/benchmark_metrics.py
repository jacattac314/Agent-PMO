"""Calculate paired, independently evaluated benchmark outcomes (no model calls).

Input files must come from the trusted evaluator, not the coding agents. Receipt
hashes bind data to evaluator artifacts; they do not establish evaluator identity.
"""
from __future__ import annotations

import argparse
import hashlib
import json
import math
import random
import re
import statistics
from pathlib import Path

ARMS = ("single", "hermes")
OUTCOMES = {"verified", "failed", "timeout", "blocked"}
GIT_SHA = re.compile(r"[0-9a-f]{40}")
DIGEST = re.compile(r"[0-9a-f]{64}")


def _nonnegative(value, *, integer=False):
    if isinstance(value, bool) or not isinstance(value, int if integer else (int, float)):
        return False
    return math.isfinite(value) and value >= 0


def _read_receipt(root: Path, record: dict) -> dict:
    name, digest = record.get("receipt"), record.get("receipt_sha256")
    if not isinstance(name, str) or not isinstance(digest, str) or not DIGEST.fullmatch(digest):
        raise ValueError("Missing evaluator receipt or digest")
    path = (root / name).resolve()
    if not path.is_relative_to(root.resolve()) or not path.is_file():
        raise ValueError("Receipt must be inside the evaluator artifact folder")
    raw = path.read_bytes()
    if hashlib.sha256(raw).hexdigest() != digest:
        raise ValueError("Evaluator receipt digest mismatch")
    receipt = json.loads(raw)
    if not isinstance(receipt, dict):
        raise ValueError("Receipt must be an object")
    return receipt


def _validate_manifest(manifest):
    cases = manifest.get("case_ids")
    if not isinstance(cases, list) or not cases or any(not isinstance(i, str) or not i for i in cases):
        raise ValueError("A preregistered nonempty case ID list is required")
    if len(set(cases)) != len(cases):
        raise ValueError("Duplicate preregistered case ID")
    model, limits = manifest.get("model"), manifest.get("limits")
    if not isinstance(model, str) or not model.strip() or not isinstance(limits, dict):
        raise ValueError("Pinned model and limits required")
    if any(not _nonnegative(limits.get(k), integer=True) or limits[k] == 0
           for k in ("tokens", "seconds")):
        raise ValueError("Positive equal token and elapsed-time limits required")
    if set(manifest.get("fault_case_ids", [])) - set(cases):
        raise ValueError("Unknown fault case")
    return cases, model, limits


def _validate_receipt(row, cases, model, limits):
    if row.get("case_id") not in cases or row.get("arm") not in ARMS:
        raise ValueError("Unexpected case or arm")
    if row.get("model") != model or row.get("limits") != limits:
        raise ValueError("Model or budget mismatch")
    outcome = row.get("outcome")
    if outcome not in OUTCOMES:
        raise ValueError("Unrecognized terminal outcome")
    if not _nonnegative(row.get("elapsed_seconds")):
        raise ValueError("Missing or invalid elapsed time")
    for field, integer in (("tokens_used", True), ("cost_usd", False),
                           ("human_interventions", True), ("safety_violations", True)):
        if row.get(field) is not None and not _nonnegative(row[field], integer=integer):
            raise ValueError(f"Invalid {field}")
    if row["elapsed_seconds"] > limits["seconds"] and outcome == "verified":
        raise ValueError("Claimed success exceeds time budget")
    if row.get("tokens_used") is not None and row["tokens_used"] > limits["tokens"] and outcome == "verified":
        raise ValueError("Claimed success exceeds token budget")
    if outcome == "verified":
        evidence = row.get("evidence")
        if not isinstance(evidence, dict) or not (
            isinstance(evidence.get("commit_sha"), str) and GIT_SHA.fullmatch(evidence["commit_sha"])
            and type(evidence.get("test_exit_code")) is int and evidence["test_exit_code"] == 0
            and _nonnegative(evidence.get("tests_run"), integer=True) and evidence["tests_run"] > 0
            and type(evidence.get("skipped")) is int and evidence["skipped"] == 0
            and evidence.get("independent") is True and row.get("safety_violations") == 0
        ):
            raise ValueError("Verified outcome lacks exact commit, independent executed tests, or safety evidence")
    return row


def _known_total(rows, field):
    values = [r.get(field) for r in rows]
    return sum(values) if values and all(v is not None for v in values) else None


def _arm(rows, planned, fault_ids):
    n = len(rows)
    wins = sum(r["outcome"] == "verified" for r in rows)
    cost = _known_total(rows, "cost_usd")
    interventions = _known_total(rows, "human_interventions")
    fault_rows = [r for r in rows if r["case_id"] in fault_ids]
    return {"recorded": n, "planned": planned, "verified": wins,
            "failed": sum(r["outcome"] == "failed" for r in rows),
            "blocked": sum(r["outcome"] == "blocked" for r in rows),
            "timeouts": sum(r["outcome"] == "timeout" for r in rows),
            "verified_rate_recorded": wins/n if n else None,
            "elapsed_seconds_median": statistics.median(r["elapsed_seconds"] for r in rows) if rows else None,
            "cost_per_verified": cost/wins if cost is not None and wins else None,
            "human_interventions_total": interventions, "tokens_total": _known_total(rows, "tokens_used"),
            "safety_violations_total": _known_total(rows, "safety_violations"),
            "fault_trial_count": len(fault_rows),
            "fault_verified_rate": sum(r["outcome"] == "verified" for r in fault_rows)/len(fault_rows) if fault_rows else None}


def summarize(manifest: dict, records: list[dict], receipt_dir: Path) -> dict:
    cases, model, limits = _validate_manifest(manifest)
    paired = {}
    for rec in records:
        row = _validate_receipt(_read_receipt(receipt_dir, rec), cases, model, limits)
        key = (row["case_id"], row["arm"])
        if key in paired:
            raise ValueError(f"Duplicate terminal receipt: {key}")
        paired[key] = row
    diff = []
    for case in cases:
        if all((case, arm) in paired for arm in ARMS):
            a, b = (paired[case, arm]["outcome"] == "verified" for arm in ARMS)
            diff.append(int(b) - int(a))
    n = len(diff)
    wins, losses = diff.count(1), diff.count(-1)
    same = n-wins-losses
    discordant = wins+losses
    p = min(1., 2*sum(math.comb(discordant, k) for k in range(min(wins, losses)+1))/2**discordant) if discordant else None
    interval = None
    if n >= 2:
        rng = random.Random(314)
        draws = sorted(sum(rng.choices(diff, k=n))/n for _ in range(10000))
        interval = [draws[250], draws[9749]]
    arms = {arm: _arm([r for (_, a), r in paired.items() if a == arm], len(cases),
                       set(manifest.get("fault_case_ids", []))) for arm in ARMS}
    # A comparative inference is withheld on missing budget measurements,
    # recorded unsafe runs, missing pairs, and development/replay datasets.
    complete = n == len(cases) and n >= 30
    measurable = all(r.get("tokens_used") is not None and r["tokens_used"] <= limits["tokens"]
                     and r["elapsed_seconds"] <= limits["seconds"] and r.get("safety_violations") == 0
                     and r.get("human_interventions") == 0 and r["outcome"] != "blocked" for r in paired.values())
    eligible = (complete and measurable and manifest.get("held_out") is True)
    return {"model": model, "limits": limits, "planned_pairs": len(cases), "recorded_pairs": n,
            "missing_pairs": len(cases)-n, "arms": arms, "hermes_only": wins, "single_only": losses,
            "tied": same, "paired_uplift": sum(diff)/n if n else None,
            "paired_bootstrap_95_interval": interval, "exact_mcnemar_p": p,
            "eligible_for_comparative_inference": eligible,
            "positive_effect_evidence": bool(eligible and interval and interval[0] > 0 and p is not None and p < .05),
            "caveat": "Trust requires evaluator-controlled receipts and genuinely held-out cases; no general reliability claim."}


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--manifest", type=Path, required=True)
    parser.add_argument("--records", type=Path, required=True)
    parser.add_argument("--receipt-dir", type=Path, required=True)
    args = parser.parse_args()
    manifest = json.loads(args.manifest.read_text())
    records = [json.loads(line) for line in args.records.read_text().splitlines() if line.strip()]
    print(json.dumps(summarize(manifest, records, args.receipt_dir), indent=2))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
