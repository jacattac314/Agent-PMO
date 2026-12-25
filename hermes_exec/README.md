# Hermes Exec

Say a command on your iPhone, approve that exact command with Face ID, and hear the real result from your Mac.

It is a small service of its own. It does not import or trust the rest of Hermes.

## Set up

You need Python 3.11 or later, and Tailscale on the Mac and the iPhone. Run this on the Mac, from the repository folder:

```bash
python3 -m venv ~/.hermes-exec/venv
~/.hermes-exec/venv/bin/pip install -r hermes_exec/requirements.txt
~/.hermes-exec/venv/bin/python -m hermes_exec setup --project ~/Projects/Agent-PMO
tailscale serve --bg --https=8444 http://127.0.0.1:8770
~/.hermes-exec/venv/bin/python -m hermes_exec serve
```

`serve` prints a one-time code. On the iPhone:

1. Open the address that `setup` printed.
2. Tap **Add this phone**, enter the code and save the passkey.
3. Tap the text box, tap the keyboard's microphone, say "git status on Agent-PMO", then tap **Ask**.
4. Check the command and tap **Approve with Face ID**.

## Commands

Built in: "git status" and "last commit". Only these run. A phrase must match completely, so "git status and push" is refused. No AI model is involved.

Dictation often gets project names wrong. If you have one project, you can leave its name out. If Hermes mishears the name, it uses that project and says so on the approval card. With several projects, it refuses and lists them.

To add one, put it in `~/.hermes-exec/config.json` and restart `serve`:

```json
"commands": {
  "tests": { "phrases": ["run the tests"], "argv": ["python3", "-m", "pytest", "-q"], "timeout_s": 300 }
}
```

## What an approval covers

Face ID signs a hash of the program and its SHA-256, every argument, the folder, environment, device, user, time limit and expiry. Before running, the service checks the signature against the stored command. It refuses the approval if:

- anything in the command changed, or the program file or folder was swapped
- it is more than two minutes old, denied or already used
- it came from a different passkey or site, or without Face ID or the device passcode

An approval is used up before the command starts, so a retry or a crash can't run it twice. If the service stops mid-command, the outcome is reported as unknown and the command is not run again.

`python -m hermes_exec audit` prints the log of every request and run and checks that no row was changed.

## What it does not protect against

- **Your other signed-in devices.** Apple and Google sync passkeys, so any device on the same account can approve after its own Face ID, fingerprint or passcode check.
- **Programs already running as you on the Mac.** They can edit these files or run commands directly. This service does not contain coding agents.
- **What a command loads.** Approving "tests" approves the command, not the test code it reads.
- **Rewriting the whole log.** Someone with access to your account could rebuild it from the start.

## From an Apple Watch or a Shortcut

This is not tested on a device yet. A Shortcut can ask and speak the result, but it cannot approve. Approval still happens on the iPhone, where the open page picks up the request.

1. Run `python -m hermes_exec token` and keep the value for the header below.
2. **Dictate Text**
3. **Get Contents of URL**: `POST` to `<address>/v1/requests`, header `Authorization: Bearer <token>`, JSON body `text` set to the dictated text.
4. **Get Contents of URL**: `GET` `<address>/v1/requests/<id>?wait=55` with the same header.
5. **Speak Text**: the `say` value.

The Watch must be able to reach your tailnet, which has to be checked first.

## Tests

```bash
pip install -r hermes_exec/requirements.txt pytest httpx
python -m pytest hermes_exec/tests -q
```
