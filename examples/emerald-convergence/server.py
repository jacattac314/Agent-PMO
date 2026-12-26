"""The example app: python3 server.py, then open http://127.0.0.1:8799. Standard library only.

The routes follow the Hermes contract: POST /chat/send, GET /chat/runs/{id}/stream (Server-Sent Events)."""
from __future__ import annotations

import json
import re
import sys
import threading
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path

import agents
from contest import HERE, Run

RUNS: dict[str, Run] = {}
LOCK = threading.Lock()
MAX_LIVE = 2
FILES = {"/": ("index.html", "text/html"), **{f"/{n}": (n, "text/javascript") for n in ("emerald-convergence.js", "fixtures.js")}}


def save(run: Run) -> None:
    if run.events and run.events[0]["data"]["mode"] == "contest" and run.events[-1]["event"] != "run.cancelled":
        (HERE / "recordings").mkdir(exist_ok=True)
        (HERE / "recordings" / f"{run.id}.json").write_text(json.dumps(run.record(), indent=1), encoding="utf-8")


class Handler(BaseHTTPRequestHandler):
    protocol_version = "HTTP/1.1"
    ask = staticmethod(agents.ask)
    available = staticmethod(agents.available)

    def log_message(self, *args):
        pass

    def reply(self, code, body, kind="application/json"):
        data = body if isinstance(body, bytes) else json.dumps(body).encode()
        self.send_response(code)
        self.send_header("Content-Type", kind + "; charset=utf-8")
        self.send_header("Content-Length", str(len(data)))
        self.send_header("Cache-Control", "no-store")
        self.end_headers()
        self.wfile.write(data)

    def trusted(self):
        """Only pages served by this app may use it. This also stops a hostile site from reaching it by DNS rebinding."""
        port = self.server.server_address[1]
        hosts = {f"127.0.0.1:{port}", f"localhost:{port}"}
        origin = self.headers.get("Origin")
        return self.headers.get("Host") in hosts and (origin is None or origin.removeprefix("http://") in hosts)

    def do_GET(self):
        if not self.trusted():
            return self.reply(403, {"error": "wrong host"})
        path = self.path.split("?")[0]
        if path in FILES:
            name, kind = FILES[path]
            return self.reply(200, (HERE / name).read_bytes(), kind)
        if path == "/agents":
            return self.reply(200, [{"id": n, "label": a["label"], "family": a["family"], "ready": self.available(n)} for n, a in agents.ROSTER.items()])
        if path == "/recordings":
            files = sorted((HERE / "recordings").glob("*.json"), key=lambda p: p.stat().st_mtime, reverse=True)
            return self.reply(200, [p.stem for p in files])
        m = re.fullmatch(r"/recordings/([0-9a-f]{12})", path)
        if m and (HERE / "recordings" / f"{m[1]}.json").exists():
            return self.reply(200, (HERE / "recordings" / f"{m[1]}.json").read_bytes())
        m = re.fullmatch(r"/chat/runs/([0-9a-f]{12})/stream", path)
        if m and m[1] in RUNS:
            return self.stream(RUNS[m[1]])
        self.reply(404, {"error": "not found"})

    def stream(self, run):
        last = self.headers.get("Last-Event-ID", "")
        self.send_response(200)
        self.send_header("Content-Type", "text/event-stream")
        self.send_header("Cache-Control", "no-store")
        self.send_header("Connection", "close")
        self.end_headers()
        self.close_connection = True
        try:
            for ev in run.stream(int(last) if last.isdigit() else 0):
                self.wfile.write(b": still here\n\n" if ev is None else f"id: {ev['id']}\ndata: {json.dumps(ev)}\n\n".encode())
                self.wfile.flush()
        except OSError:
            pass  # the page went away. The run carries on, and the page can pick it up again.

    def do_POST(self):
        if not self.trusted():
            self.close_connection = True  # its body is unread, so this connection can't be reused
            return self.reply(403, {"error": "wrong host"})
        try:
            size = int(self.headers.get("Content-Length") or 0)
            if not 0 <= size <= 20_000:
                raise ValueError
            body = json.loads(self.rfile.read(size) or b"{}")
            if not isinstance(body, dict):
                raise ValueError
        except ValueError:
            self.close_connection = True
            return self.reply(400, {"error": "that isn't a valid request"})
        m = re.fullmatch(r"/chat/runs/([0-9a-f]{12})/cancel", self.path)
        if m and m[1] in RUNS:
            RUNS[m[1]].cancel()
            return self.reply(200, {"ok": True})
        if self.path != "/chat/send":
            return self.reply(404, {"error": "not found"})
        message, names = str(body.get("message") or "").strip()[:8000], body.get("agents") or []
        contest = body.get("mode") == "contest"
        if not isinstance(names, list) or not names or len(set(map(str, names))) != len(names) or any(n not in agents.ROSTER for n in names):
            return self.reply(400, {"error": "pick at least one known agent"})
        if not contest and (not message or len(names) != 1):
            return self.reply(400, {"error": "a chat message needs some text and one agent"})
        missing = [agents.ROSTER[n]["label"] for n in names if not self.available(n)]
        if missing:
            return self.reply(503, {"error": f"not installed here: {', '.join(missing)}"})
        with LOCK:
            if sum(not r.over for r in RUNS.values()) >= MAX_LIVE:
                return self.reply(503, {"error": "two runs are already going"})
            run = Run(names, message or "Build the league standings function", ask=self.ask, on_done=save)
            RUNS[run.id] = run
            run.start(chat=not contest)
        self.reply(200, {"run": run.id})


def serve(port=8799):
    httpd = ThreadingHTTPServer(("127.0.0.1", port), Handler)
    httpd.daemon_threads = True
    return httpd


if __name__ == "__main__":
    s = serve(int(sys.argv[1]) if len(sys.argv) > 1 else 8799)
    print(f"Emerald Convergence: http://127.0.0.1:{s.server_address[1]}")
    try:
        s.serve_forever()
    except KeyboardInterrupt:
        for r in RUNS.values():
            r.cancel()
