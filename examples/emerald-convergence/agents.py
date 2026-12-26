"""Runs one real agent and reports its output as it arrives. No agent is ever simulated here."""
from __future__ import annotations

import json
import os
import shutil
import signal
import subprocess
import tempfile
import threading
import urllib.request
from pathlib import Path

ROSTER = json.loads((Path(__file__).parent / "agents.json").read_text(encoding="utf-8"))
# The same guard Hermes uses: subscription tools must not quietly switch to a billed API key
BILLED_KEYS = {"ANTHROPIC_API_KEY", "OPENAI_API_KEY", "GEMINI_API_KEY", "GOOGLE_API_KEY", "CLAUDE_API_KEY"}


class AgentError(Exception):
    pass


class Cancelled(Exception):
    pass


def available(name: str) -> bool:
    a = ROSTER[name]
    if a["kind"] == "claude":
        return shutil.which("claude") is not None
    if a["kind"] == "command":
        return shutil.which(a["command"][0]) is not None
    try:
        with urllib.request.urlopen(a["url"] + "/api/tags", timeout=1) as r:
            return any(m.get("name") == a["model"] for m in json.load(r).get("models", []))
    except (OSError, ValueError):
        return False


def ask(name: str, prompt: str, on_text, cancel: threading.Event, timeout: float = 240) -> dict:
    """Return {"text", "tokens", "cost"}. on_text(piece, thinking) is called as output arrives."""
    a = ROSTER[name]
    if cancel.is_set():
        raise Cancelled
    if a["kind"] == "ollama":
        return _ollama(a, prompt, on_text, cancel, timeout)
    if a["kind"] == "claude":
        cmd = ["claude", "-p", "--model", a["model"], "--effort", "low", "--output-format", "stream-json", "--verbose",
               "--include-partial-messages", "--tools", "", "--setting-sources", "", "--strict-mcp-config",
               "--no-session-persistence", "--system-prompt", "You are a careful software engineer. Follow the output format exactly."]
        return _process(cmd, prompt, on_text, cancel, timeout, _claude_line)
    return _process(a["command"], prompt, on_text, cancel, timeout, lambda line, out, say: (out["parts"].append(line), say(line, False)))


def _claude_line(line, out, say):
    try:
        msg = json.loads(line)
    except ValueError:
        return
    if msg.get("type") == "stream_event":
        d = msg["event"].get("delta", {})
        if d.get("type") == "text_delta":
            out["parts"].append(d["text"])
            say(d["text"], False)
        elif d.get("type") == "thinking_delta":
            say(d.get("thinking", ""), True)
    elif msg.get("type") == "result":
        if msg.get("is_error"):
            raise AgentError(str(msg.get("result") or msg.get("subtype") or "the agent reported an error")[:200])
        out["tokens"] = msg.get("usage", {}).get("output_tokens")
        out["cost"] = msg.get("total_cost_usd")


def _process(cmd, prompt, on_text, cancel, timeout, handle):
    out = {"parts": [], "tokens": None, "cost": None}
    env = {k: v for k, v in os.environ.items() if k not in BILLED_KEYS}
    with tempfile.TemporaryDirectory() as empty, tempfile.TemporaryFile("w+") as err:
        try:
            p = subprocess.Popen(cmd, stdin=subprocess.PIPE, stdout=subprocess.PIPE, stderr=err, text=True, cwd=empty,
                                 env=env, start_new_session=True)
        except OSError as e:
            raise AgentError(f"couldn't start: {e.strerror}") from e
        done, late = threading.Event(), threading.Event()

        def guard():
            waited = 0.0
            while not done.wait(.1):
                waited += .1
                if waited > timeout:
                    late.set()
                if cancel.is_set() or late.is_set():
                    try:
                        os.killpg(p.pid, signal.SIGKILL)
                    except ProcessLookupError:
                        pass
                    return

        threading.Thread(target=guard, daemon=True).start()
        try:
            try:
                p.stdin.write(prompt)
                p.stdin.close()
            except BrokenPipeError:
                pass
            for line in p.stdout:
                handle(line, out, on_text)
            code = p.wait()
        finally:
            done.set()
            if p.poll() is None:
                os.killpg(p.pid, signal.SIGKILL)
                p.wait()
            p.stdout.close()
        if cancel.is_set():
            raise Cancelled
        if late.is_set():
            raise AgentError(f"timed out after {timeout:.0f} s")
        if code:
            err.seek(0)
            raise AgentError((err.read().strip().splitlines() or [f"exited with code {code}"])[-1][:200])
    return _result(out)


def _ollama(a, prompt, on_text, cancel, timeout):
    out = {"parts": [], "tokens": None, "cost": 0}
    body = json.dumps({"model": a["model"], "messages": [{"role": "user", "content": prompt}], "stream": True}).encode()
    req = urllib.request.Request(a["url"] + "/api/chat", body, {"Content-Type": "application/json"})
    try:
        with urllib.request.urlopen(req, timeout=timeout) as r:
            for line in r:
                if cancel.is_set():
                    raise Cancelled
                m = json.loads(line)
                if m.get("error"):
                    raise AgentError(str(m["error"])[:200])
                msg = m.get("message", {})
                if msg.get("thinking"):
                    on_text(msg["thinking"], True)
                if msg.get("content"):
                    out["parts"].append(msg["content"])
                    on_text(msg["content"], False)
                if m.get("done"):
                    out["tokens"] = m.get("eval_count")
    except (OSError, ValueError) as e:
        raise AgentError(f"local model: {e}"[:200]) from e
    return _result(out)


def _result(out):
    text = "".join(out["parts"]).strip()
    if not text:
        raise AgentError("the agent returned nothing")
    return {"text": text, "tokens": out["tokens"], "cost": out["cost"]}
