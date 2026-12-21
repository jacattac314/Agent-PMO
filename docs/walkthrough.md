# Example run: from phone to evidence

[Back to the showcase](../README.md)

This is an illustrative test scenario, not a recorded execution. The project name and test counts are synthetic.

> “Run the unit tests for Demo Project. Tell me what failed.”

1. **Route.** The operator sees Demo Project and its selected development device before the job is dispatched.
2. **Check policy.** The request becomes a supported test action scoped to that project. If the execution request expands beyond that scope, stop and surface an approval or denial instead of treating agent output as permission.
3. **Handle an offline node.** If the selected device is unavailable, show **Queued**. When it reconnects, check that the job is still valid before proceeding. Do not silently switch to a different checkout.
4. **Collect evidence.** Record the job ID, selected device, exit status, and a redacted test report. Surface the test failure separately from any suggestion to fix it.
5. **Report the result.** Example: **“Tests finished on the project device: 11 passed, 1 failed. Nothing was published.”**

## What should happen in the edge cases?

| Input | Expected evidence |
| --- | --- |
| Approval denied | A recorded decision and no device dispatch. |
| Device disconnects mid-run | Interrupted or unresolved state; no fabricated test count. |
| Test fails | Failure summary with a bounded evidence reference and no claim that the fix was applied. |
| A retry repeats a job ID | Existing job reused or explicitly reviewed; no duplicate side effect. |
