# Findings: Asana-backed delivery (December 2026)

What we learned while turning Hermes into a delivery controller that takes work from Asana, delegates it and checks the result itself. Procedures are in [Runbook 0005](../runbooks/0005-asana-delivery-controller.md). This page records evidence at one point in time.

## Result

One real task went from Asana to a verified, saved result.

| Step | What happened |
| :--- | :--- |
| Claim | Hermes chose the approved task and waited until its claim could be read back from Asana |
| Build | One agent wrote `assurance/run_ledger.py` in its own worktree, on the first attempt |
| Checks | Hermes ran three checks on a fresh checkout of the commit: 8, 10 and 90 tests passed |
| Review | A second agent approved that exact commit, with evidence for each criterion |
| Save | Evidence, state and completion were written to Asana and read back |
| Repeat | Later passes did not start the task again, and the parent workstream stayed open |

The verified commit is `6e048ab`. A separate audit repeated the checks and broke the ledger in 12 ways. Its tests caught all 12.

## What was wrong before

- **A reply counted as proof.** Work was marked `verified` when an agent answered with any text. No check had to run, and the reviewer's answer was never read. Jobs sent outside the heartbeat had the same fault.
- **Alerts never left.** The duplicate filter treated every heartbeat alert as a repeat of itself.

## Faults found while building

| Fault | Effect | Fix |
| :--- | :--- | :--- |
| `Allowed paths: .` was accepted | A task could have covered the whole repository | An empty path is now unsafe |
| `Approved by: no` counted as approval | A refusal would have started the work | Common refusals now hold the task |
| A pause did not reach tasks already queued in the same pass | One more task could start after the limit on failures | The rule is checked again just before each start |
| An old "verified" comment could be sent after the task changed | Asana could show a result for different requirements | Every such write is checked again when it is sent |
| Waiting for approval hid a worse status | A NO-GO workstream looked like STANDBY | The worse status now stays visible |
| An agent allowed to edit `tests` could replace a failing test | Only the reviewer could stop it | If the agent touches tests, the original ones must pass on its code too |
| Accented file names were read in Git's escaped form | Allowed files were refused as out of scope | Names are now read exactly |
| `/ops` sent signed-out users to a page that did not exist | Nobody could sign in from a browser | The ask box takes the access key |
| A test wrote through a link when run as root | It overwrote `/etc/passwd` in a disposable test container | The test uses a throwaway file. Do not run the tests on commit `5528d8f` as root |

## What we learned

1. **Check the result, not the report.** The agent's summary is stored, but nothing in it can clear a task.
2. **A write is not saved until it is read back.** This made lost replies and repeated runs safe.
3. **Approving every task was the bottleneck.** The one real run waited far longer for approval than it took to do. Standing approval replaces that wait for safe, reversible work.
4. **Good checks matter more once approval is automatic.** A builder can write tests that agree with its own mistake. Standing approval therefore needs a check the builder cannot edit.
5. **Breaking the code on purpose is the best test of the tests.** It found gaps that passing suites did not.

## Standing approval

A grant is kept in the hub's private config, not in Asana, where anyone who can edit a task could add one. It covers a task only if all of these are true:

- It is marked reversible, and every allowed path is inside a granted folder.
- At least one of its checks is protected from the building agent.
- It deletes no files.
- The project is under its daily limit, and the last two tasks did not both need a decision.

Anything else waits for a named person. Merging always does.

## Not proven yet

- **Unattended running.** In the real delivery, a Claude session started each pass and carried the Asana reads and writes. The direct Asana connection has been tested only against a fake server.
- **The Mac service.** The setup command and the hub were tested on Linux. The macOS background service has not been run.
- **Failure handling on real work.** The real task passed first time. Failed checks, reviewer disagreement, cancellation, retries and lost connections are proven only in tests.
- **Reviewer independence.** Both agents were models from one vendor and may share blind spots.
- **The ledger in use.** The recorder has been run by hand against real GitHub history, but not yet by a hub on its own schedule.
- **Agent isolation.** A worktree separates files, but it is not a security sandbox. Tests that an agent writes run with the hub user's permissions.
