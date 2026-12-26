# 0009: Claude Code Remote Control as the MVP Control Path

- **Status:** Proposed
- **Date:** 2026-12-25
- **Tracks:** `hermes` | `voice`

## Context

The Hermes product spec asks for control of every device from a phone, laptop or watch, with approval of each exact command and no added recurring cost. Building that means a voice gateway, a daemon on every host, an approval engine and a second chat client. Claude Code Remote Control already connects the Claude app and claude.ai/code to a Claude Code session on the Mac Studio, forwards each permission prompt to the phone, and needs no open ports. The hub already sits on a private tailnet ([ADR 0003](0003-hub-and-spoke-tailnet-topology.md)).

## Decision

- For the MVP, the control path is: Claude app or browser, then Remote Control, then Claude Code on the Mac Studio, then SSH over the tailnet to other devices.
- The server runs with `remote-control/settings.json`: manual permission mode, bypass and auto modes disabled, `ssh` always asks, and only `devstat.py` read-only checks and `tailscale status` skip the prompt.
- `devstat.py` accepts only a device alias and a check name from fixed tables. It never forwards free text to a remote shell.
- The Hermes hub keeps scheduled heartbeat work and its approvals. It is not a second chat for interactive control.

## Alternatives Considered

- **Build the Hermes voice gateway and host daemons first:** closer to the full spec, but weeks of work before the first remote command, and it adds an approval engine that Claude Code already provides.
- **iOS Shortcuts with Run Script over SSH:** free and native, but unreliable on Apple Watch and without per-command review.
- **SMS or phone calls through a hosted provider:** reachable from any phone, but adds a recurring cost.

## Consequences

- **Positive:** Works with what is already installed; every state-changing command is approved on the phone; nothing listens on a public interface.
- **Negative / Trade-offs:** The Mac Studio process is a single door, so it needs a keep-alive job; Remote Control runs commands but cannot see the screen; Windows needs OpenSSH Server because Tailscale SSH has no Windows server; approval prompts depend on Claude Code's rule matching, so the allow list stays small.
