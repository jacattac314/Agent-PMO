# Device notes for Claude

Follow these rules when the operator asks you to check or change something on another device.

## Reading

- Use `python3 remote-control/devstat.py list` to see the devices, and `python3 remote-control/devstat.py <alias> <check>` for `up`, `disk`, `os` or `battery`. These run without a prompt.
- Use `tailscale status` to see which devices are online.

## Changing anything

- Run one plain command per call: `ssh <target> '<command>'`, using the target from `remote-control/devices.json`. The operator approves each one on their phone.
- Never chain commands with `&&`, `;` or pipes inside one approval, and never wrap them in a script to avoid a prompt.
- Never use `sudo`, never force-push, and never merge to `main`. Code changes go on a branch for the operator to review.
- If a command fails, show the real output and stop. Do not retry with a different form of the same command.

## Reporting

- Lead with the result in one line, then the exact command and its output.
- Say plainly when a device is offline or did not answer, instead of guessing.
