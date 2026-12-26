# Runbook: Remote Control MVP

- **Owner / Track:** `hermes`
- **Target Host(s):** Mac Studio | MacBook | Surface | Mobile
- **Last Verified:** Not yet run on hardware

## Purpose

Set up phone and laptop control of every machine through Claude Code Remote Control on the Mac Studio and SSH over the tailnet. See [ADR 0009](../adrs/0009-remote-control-as-mvp-control-path.md).

## Prerequisites

- Claude Code signed in on the Mac Studio with a Pro or higher plan (Remote Control does not work with API keys).
- Tailscale running on every device, all in the same tailnet.
- The Claude app on the iPhone, signed in to the same account.

## Procedure

1. **MacBook:** turn on System Settings > General > Sharing > Remote Login, limited to your user.
2. **Surface:** add the Windows optional feature OpenSSH Server, start the `sshd` service, and allow it only from the tailnet. Tailscale SSH cannot act as a server on Windows.
3. **Mac Studio:** create an SSH key if needed and copy it to each device. Connect once by hand to each one so its host key is saved; `devstat.py` refuses unknown host keys.
4. In this repository, copy `remote-control/devices.example.json` to `remote-control/devices.json` and fill in each `user@host` with tailnet names. The file is ignored by git.
5. Run `python3 remote-control/devstat.py list`, then `python3 remote-control/devstat.py <alias> up` for each device.
6. Start the server from the repository root:

   ```bash
   claude remote-control --spawn worktree --settings remote-control/settings.json --name "Mac Studio"
   ```

   Answer `y` to the one-time confirmation.
7. Optional: install `remote-control/com.agentpmo.remote-control.plist.example` as a launch agent so the server restarts after a crash or reboot.

## Verification

1. On the iPhone, open the Mac Studio session and ask "is the MacBook up?". It answers without a prompt and shows `exit=0`.
2. Ask "list the files in my home folder on the MacBook". A permission prompt with the exact `ssh` command appears on the phone. Deny it and confirm nothing ran.
3. Ask the same again and approve. Output appears on the phone and at claude.ai/code at the same time.
4. Turn the Surface's Wi-Fi off and ask for its disk space. The answer says it did not respond, with a non-zero exit.
5. Reboot the Mac Studio. With the launch agent installed, the session is reachable again within a few minutes.

## Rollback / Recovery

- Stop the server with Ctrl+C, or `launchctl bootout gui/$(id -u)/com.agentpmo.remote-control` if the launch agent is installed.
- Turn off Remote Login on the MacBook and stop `sshd` on the Surface to remove remote access entirely.
- Within about four hours of a stop, `claude remote-control` in the same folder brings back the earlier sessions.
