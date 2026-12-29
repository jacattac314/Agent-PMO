# Independent paired evaluation

## Reuse audit (pinned source)

Both upstream repositories were cloned and source-read without installing anything.
Both inspected versions carry MIT licenses. This contribution uses their public
data contract and architecture patterns, not copied implementation code.

| Upstream source | Reusable behavior | Hermes decision |
| --- | --- | --- |
| [Hawk eval units][hawk-units] | A unit only completes when all expected logs have terminal states | Require the entire registered paired case population |
| [Hawk scan ledger][hawk-ledger] | Distinct completion, failure and loss markers | Reuse controller SQLite attempts, not S3 or another scheduler |
| [Inspect precomputed scorer][inspect-precomputed] | Accept external scores indexed by sample ID | Emit its JSON contract with one file per arm |
| [Inspect offline scoring][inspect-score] | Score recorded logs separately from execution | Score existing controller records without model calls |
| [Inspect eval sets][inspect-set] | Run collections with bounded retries and persisted logs | Keep existing controller retry, authorization and worktree isolation |

Hawk's deployment uses infrastructure and dependencies beyond the zero-spend local
scope. Inspect's full runtime is not installed. The portable score-file format
is the initial interoperability boundary; end-to-end import in a pre-existing
Inspect environment remains a follow-up.

[hawk-units]: https://github.com/METR/hawk/blob/356845c2f2eb5c80387a29c6bdea6a3efbea540e/hawk/hawk/runner/eval_set_units.py
[hawk-ledger]: https://github.com/METR/hawk/blob/356845c2f2eb5c80387a29c6bdea6a3efbea540e/hawk/hawk/runner/scan_ledger.py
[inspect-precomputed]: https://github.com/UKGovernmentBEIS/inspect_ai/blob/beca79fed4f65ea650411da40565d0208697d901/src/inspect_ai/scorer/_precomputed.py
[inspect-score]: https://github.com/UKGovernmentBEIS/inspect_ai/blob/beca79fed4f65ea650411da40565d0208697d901/src/inspect_ai/_eval/score.py
[inspect-set]: https://github.com/UKGovernmentBEIS/inspect_ai/blob/beca79fed4f65ea650411da40565d0208697d901/src/inspect_ai/_eval/evalset.py

## Operator workflow

1. Enqueue distinct baseline and candidate tasks in approval-required state
   using the existing controller, so they cannot dispatch before registration.
   Give them the same project, repository path, title, description, acceptance criteria, test
   command and base commit. Distinguish the arms via source or configuration.
   Keep the actual treatment (agent/instruction revision) and assignments
   in operator-owned experiment records.
2. Before executing them, register all pairs and retain the manifest's SHA-256
   in a separate trusted location. Example shape (replace all example values):

   ```json
   {
     "version": 1,
     "cases": [
       {
         "id": "case-01",
         "baseline": "baseline-task-id",
         "candidate": "candidate-task-id",
         "base_commit": "aaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaa"
       }
     ]
   }
   ```

3. Authorize each task normally. The evaluator does not dispatch anything.
   Use an existing controller ledger from PR #25 or later.
4. Evaluate the first attempt for every case. Capture the report before retries;
   a retried task invalidates the pair because the existing ledger stores the
   base commit on the mutable task, not per execution:

   ```bash
   python3 -m hermes.cli benchmark \
     --db controller.sqlite3 --manifest paired.json \
     --manifest-sha256 "$REGISTERED_DIGEST"
   ```

5. For an already installed Inspect environment, run the same command with
   `--inspect-arm baseline` or `--inspect-arm candidate` and redirect stdout to
   separate files. Use Inspect's `precomputed_scores(path, on_missing="error")`
   against logs with matching sample IDs and one epoch per case.
   A nonzero exit code can still accompany valid JSON for a completed regression.

Exit 0 means all pairs completed with no observed per-case regression; exit 1
means regression or incomplete results; exit 2 means the input was rejected.
Pass rates use the entire registered population. Missing, invalid and unfinished
cases prevent a complete report and Inspect export. One improvement cannot
cancel a regression. Neither a zero exit code nor equal scores authorize promotion.

## Trust boundary

This is independent **post-hoc scoring logic**, not new test execution, source
review, proof of model identity, or independently authenticated evidence.
A trusted controller ledger is required. The evaluator reuses the controller's
commit/test/reviewer evidence predicate and checks matching task contracts.
It opens SQLite read-only in one transaction; no raw transcripts, file paths,
review notes, prompts, or command output appear in the report. It cannot verify
preregistration timing, treatment assignments, or detect a fully forged
database with coherent fake evidence. It counts only single-attempt tasks rather than selecting best retries.
Retried tasks are invalid until immutable per-attempt provenance exists. Keep the input files private and retain their provenance.

No automatic promotion, routing changes, approval changes, infrastructure,
network calls, recurring cost or new package dependency is introduced.
