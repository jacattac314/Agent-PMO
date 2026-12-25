# Remote Control MVP

Control your machines from your phone or any browser, with no new service and no added cost.

```text
iPhone (Claude app)  ─┐
                      ├─► Remote Control relay ─► Claude Code on the Mac Studio ─► SSH over the tailnet ─► MacBook / Surface / phone
Laptop (claude.ai/code)┘        (outbound only)       (this repo, these settings)
```

1. You type or dictate a request in the Claude app, or at claude.ai/code on a laptop.
2. [Remote Control](https://code.claude.com/docs/en/remote-control) hands it to the Claude Code session running on the Mac Studio. The Mac only makes outbound connections.
3. Claude proposes one command. Read-only device checks run at once; anything else shows up on your phone as a permission prompt with the exact command.
4. The command runs over SSH on your Tailscale tailnet, and the real output comes back to every connected screen.

This replaces, for a first version, the custom voice gateway, per-host daemons and approval engine described in the Hermes spec. See [ADR 0009](../adrs/0009-remote-control-as-mvp-control-path.md) for why, and [runbook 0006](../runbooks/0006-remote-control-mvp.md) for setup.

## Files

| File | What it is |
| :--- | :--- |
| `settings.json` | Claude Code permissions for the remote-control server: manual approval, bypass and auto modes off, a short read-only allow list, and `ssh` always asks. |
| `devstat.py` | Read-only checks (`up`, `disk`, `os`, `battery`) on one device. It takes only an alias and a check name from fixed tables, so it can run without a prompt. |
| `devices.example.json` | Template for the local `devices.json` (not committed) that maps aliases to SSH targets. |
| `device-notes.md` | Instructions Claude follows when you ask it to do something on another device. |
| `com.agentpmo.remote-control.plist.example` | Optional launchd job that keeps the server running on the Mac Studio. |
| `test_devstat.py` | Tests for the script and for the permission rules. |

## Quick use

From the repository root on the Mac Studio:

```bash
cp remote-control/devices.example.json remote-control/devices.json   # then fill in real targets
python3 remote-control/devstat.py list
python3 remote-control/devstat.py macbook up
claude remote-control --spawn worktree --settings remote-control/settings.json --name "Mac Studio"
```

Then open the Claude app on your iPhone, pick the Mac Studio session and ask, for example, "how much disk is free on the Surface?"

## What is not in the MVP

- Texting from outside the Claude app (a Telegram bot is the free candidate) and phone calls (needs a paid voice service).
- Apple Watch control: SSH shortcuts are unreliable on watchOS, so use the iPhone for now.
- The Samsung phone: SSH through Termux is possible but not tested.
- Screen control: Remote Control runs commands; it does not see or click the screen.
