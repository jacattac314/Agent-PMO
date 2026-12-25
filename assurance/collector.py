"""Build assurance evidence from independently fetched GitHub API responses."""
from assurance.gate import validate
from assurance.history import record

def collect(pr, runs, files, reviews, workflow_id):
    sha = pr["head"]["sha"]
    author = pr["user"]["login"]
    matching = [r for r in runs if r.get("head_sha") == sha and r.get("workflow_id") == workflow_id and r.get("event") == "push"]
    latest = max(matching, key=lambda r: r["id"], default={})
    by_user = {}
    for review in sorted(reviews, key=lambda r: r["id"]):
        if review.get("commit_id") == sha and review.get("state") in ("APPROVED","CHANGES_REQUESTED","DISMISSED"):
            by_user[review["user"]["login"]] = review["state"]
    reviewer = next((u for u,s in by_user.items() if u != author and s == "APPROVED"), None)
    return dict(sha=sha, ci_sha=latest.get("head_sha"), ci_conclusion=latest.get("conclusion") if latest.get("status") == "completed" else None,
        functional_diff_verified=any(f["filename"].startswith("assurance/") and f["filename"].endswith(".py") and f.get("status") != "removed" and f.get("changes",0)>0 for f in files),
        architecture_updated=any(f["filename"]=="docs/architecture/HERMES-SYSTEM.md" and f.get("status")!="removed" and f.get("changes",0)>0 for f in files),
        pr_open=pr.get("state")=="open", author=author, reviewer=reviewer, review_sha=sha if reviewer else None, review_result="approved" if reviewer and "CHANGES_REQUESTED" not in by_user.values() else None)

def evaluate(path, hour, evidence, previous_sha=None):
    failures = validate(evidence, previous_sha)
    count, escalate = record(path, hour, not failures)
    return {"failures": failures, "consecutive_incomplete": count, "corrective_dispatch_required": escalate}
