"""Fail-closed hourly evidence gate; external evidence must be independently retrieved."""
import re

def validate(record, previous_sha=None):
    errors = []
    sha = record.get("sha", "")
    if not isinstance(sha, str) or not re.fullmatch(r"[0-9a-f]{40}", sha) or sha == previous_sha:
        errors.append("missing or unchanged commit")
    if record.get("ci_sha") != sha or record.get("ci_conclusion") != "success":
        errors.append("CI not successful for exact commit")
    if record.get("functional_diff_verified") is not True:
        errors.append("functional diff not verified")
    if record.get("architecture_updated") is not True:
        errors.append("architecture not updated")
    if record.get("pr_open") is not True:
        errors.append("no open PR")
    author, reviewer = record.get("author"), record.get("reviewer")
    if not author or not reviewer or author == reviewer or record.get("review_sha") != sha or record.get("review_result") != "approved":
        errors.append("independent review missing")
    return errors

def escalation(consecutive_incomplete):
    return consecutive_incomplete >= 2
