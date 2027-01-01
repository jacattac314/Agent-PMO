"""End-to-end tests for ntfy mobile alerts, local voice pipeline, read-only GitHub PR checks, and live Hub<->Worker HTTP."""

from __future__ import annotations

import base64
import http.server
import json
import socket
import tempfile
import threading
import time
import unittest
import urllib.error
import urllib.request
from pathlib import Path
from typing import Any

import uvicorn

from hermes.github_readonly import GitHubReadOnlyClient
from hermes.hub import create_hub_app
from hermes.notifications import NotificationDispatcher
from hermes.providers import FakeProvider
from hermes.storage import HermesStore
from hermes.voice import FakeVoiceBackend, VoicePipeline
from hermes.worker import create_worker_app


def _free_port() -> int:
    with socket.socket(socket.AF_INET, socket.SOCK_STREAM) as s:
        s.bind(("127.0.0.1", 0))
        return int(s.getsockname()[1])


class _LiveASGI:
    def __init__(self, app: Any) -> None:
        self.port = _free_port()
        self.url = f"http://127.0.0.1:{self.port}"
        self._config = uvicorn.Config(app, host="127.0.0.1", port=self.port, log_level="error")
        self._server = uvicorn.Server(self._config)
        self._thread = threading.Thread(target=self._server.run, daemon=True)

    def __enter__(self) -> "_LiveASGI":
        self._thread.start()
        deadline = time.monotonic() + 5.0
        while time.monotonic() < deadline:
            try:
                with socket.create_connection(("127.0.0.1", self.port), timeout=0.2):
                    return self
            except OSError:
                time.sleep(0.05)
        raise RuntimeError(f"Server on {self.url} failed to start")

    def __exit__(self, *_exc: Any) -> None:
        self._server.should_exit = True
        self._thread.join(timeout=5.0)


def _http_json(
    method: str,
    url: str,
    *,
    body: dict[str, Any] | None = None,
    headers: dict[str, str] | None = None,
) -> tuple[int, dict[str, Any], dict[str, str]]:
    data = json.dumps(body).encode("utf-8") if body is not None else None
    req_headers = dict(headers or {})
    if data is not None:
        req_headers.setdefault("Content-Type", "application/json")
    req = urllib.request.Request(url, data=data, headers=req_headers, method=method)
    try:
        with urllib.request.urlopen(req, timeout=5) as resp:
            raw = resp.read().decode("utf-8", errors="replace")
            return int(resp.status), (json.loads(raw) if raw.startswith("{") else {"raw": raw}), dict(resp.headers.items())
    except urllib.error.HTTPError as exc:
        raw = exc.read().decode("utf-8", errors="replace")
        return int(exc.code), (json.loads(raw) if raw.startswith("{") else {"raw": raw}), dict(exc.headers.items())


class VoiceNtfyGitHubE2ETests(unittest.TestCase):
    def test_ntfy_real_local_http_delivery_redaction_and_dedup(self) -> None:
        received: list[dict[str, Any]] = []

        class Handler(http.server.BaseHTTPRequestHandler):
            def do_POST(self) -> None:
                length = int(self.headers.get("Content-Length", "0"))
                body = self.rfile.read(length).decode("utf-8")
                received.append({"path": self.path, "headers": dict(self.headers.items()), "body": body})
                self.send_response(200)
                self.end_headers()
                self.wfile.write(b'{"id":"ok"}')

            def log_message(self, *_args: Any) -> None:
                return

        srv = http.server.ThreadingHTTPServer(("127.0.0.1", 0), Handler)
        port = srv.server_address[1]
        th = threading.Thread(target=srv.serve_forever, daemon=True)
        th.start()
        store = HermesStore(":memory:")
        try:
            disp = NotificationDispatcher(
                store=store,
                ntfy_topic_url=f"http://127.0.0.1:{port}/hermes-alerts",
                ntfy_auth_token="ntfy-tok",
            )
            r1 = disp.send(
                title="Approval needed",
                message="Merge sk-proj-1234567890abcdef from /Users/jack/Projects/demo",
                priority="high",
                event_key="evt-1",
            )
            self.assertTrue(r1["ok"])
            self.assertTrue(r1["channels"]["ntfy"]["ok"])
            self.assertEqual(len(received), 1)
            self.assertNotIn("sk-proj-1234567890abcdef", received[0]["body"])
            self.assertNotIn("/Users/jack/", received[0]["body"])
            self.assertEqual(received[0]["headers"].get("Authorization"), "Bearer ntfy-tok")

            # Duplicate event_key is silently deduplicated
            r2 = disp.send(title="Approval needed", message="duplicate", event_key="evt-1")
            self.assertTrue(r2["deduplicated"])
            self.assertEqual(len(received), 1)
        finally:
            srv.shutdown()
            srv.server_close()
            store.close()

    def test_local_voice_pipeline_discards_audio_and_benchmarks_engines(self) -> None:
        mlx_fake = FakeVoiceBackend(name="mlx-whisper", transcript_fn=lambda b: b.decode("utf-8"), simulated_latency_ms=1.0)
        cpp_fake = FakeVoiceBackend(name="whisper.cpp", transcript_fn=lambda b: "run unit test demo", simulated_latency_ms=2.0)

        pipe = VoicePipeline(mlx_fake)
        res = pipe.transcribe_and_discard(b"run unit tests demo", content_type="audio/webm")
        self.assertTrue(res["ok"])
        self.assertEqual(res["transcript"], "run unit tests demo")
        self.assertTrue(res["audio_discarded"])
        self.assertIsNotNone(mlx_fake.last_temp_path)
        self.assertFalse(mlx_fake.last_temp_path.exists())

        with self.assertRaises(ValueError):
            pipe.transcribe_and_discard(b"x", content_type="text/plain")

        bench = VoicePipeline.benchmark(b"run unit tests demo", [cpp_fake, mlx_fake], expected_transcript="run unit tests demo")
        self.assertEqual(bench[0]["engine"], "mlx-whisper")
        self.assertEqual(bench[0]["wer"], 0.0)
        self.assertGreater(bench[1]["wer"], 0.0)

    def test_github_readonly_pr_check_first_useful_slice(self) -> None:
        def fake_get(url: str, _headers: dict[str, str], _timeout: int) -> tuple[int, str]:
            if url.endswith("/pulls/42"):
                return 200, json.dumps({"title": "Fix routing", "html_url": "https://github.com/o/r/pull/42", "head": {"sha": "b" * 40}})
            if url.endswith("/check-runs"):
                return 200, json.dumps(
                    {
                        "check_runs": [
                            {"name": "pytest", "status": "completed", "conclusion": "failure", "details_url": "https://github.com/o/r/runs/9"},
                            {"name": "lint", "status": "completed", "conclusion": "success", "details_url": "https://github.com/o/r/runs/10"},
                        ]
                    }
                )
            return 404, "{}"

        gh = GitHubReadOnlyClient(allowed_repos={"o/r"}, http_get=fake_get)
        summary = gh.get_pr_check_summary("o/r", 42)
        self.assertTrue(summary["read_only"])
        self.assertEqual(summary["overall"], "failed")
        self.assertEqual(len(summary["failed_checks"]), 1)
        self.assertEqual(summary["failed_checks"][0]["name"], "pytest")
        self.assertIn("https://github.com/o/r/runs/9", summary["failed_checks"][0]["url"])

        with self.assertRaises(PermissionError):
            gh.get_pr_check_summary("unlisted/repo", 1)
        with self.assertRaises(PermissionError):
            gh._get_json("/repos/o/r/pulls/42", method="POST")

    def test_live_hub_and_surface_worker_http_end_to_end(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            base = Path(td)
            proj = base / "Projects" / "Agent-PMO"
            proj.mkdir(parents=True)
            worker_store = HermesStore(base / "worker.sqlite")
            hub_store = HermesStore(base / "hub.sqlite")

            worker_app = create_worker_app(
                node_id="surface",
                platform_override="windows",
                store=worker_store,
                allowed_roots=[base / "Projects"],
                providers={"codex": FakeProvider("codex"), "claude": FakeProvider("claude")},
                auth_token="worker-secret-token",
            )

            with _LiveASGI(worker_app) as worker_srv:
                nodes = [
                    {"node_id": "mac-studio", "role": "hub", "platform": "macos", "url": "http://127.0.0.1:8765", "online": True},
                    {"node_id": "surface", "role": "worker", "platform": "windows", "url": worker_srv.url, "online": False},
                ]
                gh_mock = GitHubReadOnlyClient(
                    allowed_repos={"jacattac314/Agent-PMO"},
                    http_get=lambda u, _h, _t: (
                        200,
                        json.dumps({"title": "CI check", "html_url": "https://github.com/jacattac314/Agent-PMO/pull/1", "head": {"sha": "c" * 40}})
                        if "/pulls/" in u
                        else json.dumps({"check_runs": [{"name": "ci", "status": "completed", "conclusion": "success", "details_url": "https://github.com/jacattac314/Agent-PMO/runs/1"}]}),
                    ),
                )
                hub_app = create_hub_app(
                    store=hub_store,
                    allowed_roots=[base / "Projects"],
                    providers={"claude": FakeProvider("claude"), "codex": FakeProvider("codex"), "gemini": FakeProvider("gemini")},
                    operator_token="op-secret-token",
                    node_auth_token="worker-secret-token",
                    nodes_config=nodes,
                    voice_pipeline=VoicePipeline(FakeVoiceBackend(name="mlx-whisper", transcript_fn=lambda b: b.decode("utf-8"))),
                    github_client=gh_mock,
                )

                with _LiveASGI(hub_app) as hub_srv:
                    # 1. PWA & manifest & authenticated sandboxed preview CSP
                    st_pwa, pwa_body, _ = _http_json("GET", f"{hub_srv.url}/chat")
                    self.assertEqual(st_pwa, 200)
                    self.assertIn("HERMES", pwa_body["raw"])
                    st_prev_unauth, _, _ = _http_json("GET", f"{hub_srv.url}/preview/demo.html")
                    self.assertEqual(st_prev_unauth, 401)
                    auth_headers = {"Authorization": "Bearer op-secret-token"}
                    st_prev, _, prev_headers = _http_json("GET", f"{hub_srv.url}/preview/demo.html", headers=auth_headers)
                    self.assertEqual(st_prev, 200)
                    self.assertIn("sandbox", prev_headers.get("content-security-policy", prev_headers.get("Content-Security-Policy", "")))

                    # 2. Unauthenticated chat write rejected (401); wrong CSRF Origin rejected (403)
                    st_unauth, _, _ = _http_json("POST", f"{hub_srv.url}/chat/send", body={"message": "hi"})
                    self.assertEqual(st_unauth, 401)
                    st_csrf, _, _ = _http_json(
                        "POST",
                        f"{hub_srv.url}/chat/send",
                        body={"message": "hi"},
                        headers={**auth_headers, "Origin": "https://evil.example"},
                    )
                    self.assertEqual(st_csrf, 403)

                    # 2b. Job and approval records (payloads, transcripts) need the operator token to read
                    for private in ("/jobs", "/approvals"):
                        st_priv, _, _ = _http_json("GET", f"{hub_srv.url}{private}")
                        self.assertEqual(st_priv, 401, private)
                        st_priv_ok, priv_body, _ = _http_json("GET", f"{hub_srv.url}{private}", headers=auth_headers)
                        self.assertEqual(st_priv_ok, 200, private)
                        self.assertIn(private.strip("/"), priv_body)

                    # 3. Worker health probe authenticates with constant-time Bearer token & detects Windows Surface
                    st_wh, wh_body, _ = _http_json("GET", f"{hub_srv.url}/nodes/surface/health", headers=auth_headers)
                    self.assertEqual(st_wh, 200)
                    self.assertTrue(wh_body["online"])
                    self.assertEqual(wh_body["platform"], "windows")

                    # 4. Forward `/chat/send` turn directly to Surface Windows worker via `node_id`
                    st_fwd, fwd_body, _ = _http_json(
                        "POST",
                        f"{hub_srv.url}/chat/send",
                        body={"message": "@codex check surface status", "project": "Agent-PMO", "node_id": "surface"},
                        headers=auth_headers,
                    )
                    self.assertEqual(st_fwd, 200)
                    self.assertTrue(fwd_body["ok"])
                    self.assertEqual(fwd_body["forwarded_to"], "surface")

                    # 5. FTS5 search finds the forwarded Surface conversation in hub memory
                    st_srch, srch_body, _ = _http_json("GET", f"{hub_srv.url}/chat/search?q=surface", headers=auth_headers)
                    self.assertEqual(st_srch, 200)
                    self.assertGreaterEqual(len(srch_body["results"]["messages"]), 1)

                    # 6. Local voice endpoint transcribes, discards audio, and dispatches
                    audio_b64 = base64.b64encode(b"@claude summarize readiness").decode("ascii")
                    st_v, v_body, _ = _http_json(
                        "POST",
                        f"{hub_srv.url}/chat/voice",
                        body={"audio_b64": audio_b64, "content_type": "audio/webm", "project": "Agent-PMO"},
                        headers=auth_headers,
                    )
                    self.assertEqual(st_v, 200)
                    self.assertTrue(v_body["voice"]["audio_discarded"])
                    self.assertTrue(v_body["turn"]["ok"])

                    # 7. GitHub read-only PR status endpoint
                    st_gh, gh_body, _ = _http_json(
                        "GET",
                        f"{hub_srv.url}/github/pr-status?repo=jacattac314/Agent-PMO&pr=1",
                        headers=auth_headers,
                    )
                    self.assertEqual(st_gh, 200)
                    self.assertEqual(gh_body["overall"], "passed")

                    # 8. 12-point readiness & audit chain verification
                    st_r, r_body, _ = _http_json("GET", f"{hub_srv.url}/hermes/readiness", headers=auth_headers)
                    self.assertEqual(st_r, 200)
                    self.assertEqual(r_body["total"], 12)
                    self.assertGreaterEqual(r_body["score"], 10)
                    st_a, a_body, _ = _http_json("GET", f"{hub_srv.url}/audit/verify", headers=auth_headers)
                    self.assertEqual(st_a, 200)
                    self.assertTrue(a_body["ok"])

                    # 9. HttpOnly session unlock & human-only approval enforcement over HTTP
                    st_unlock, _, unlock_hdrs = _http_json(
                        "POST",
                        f"{hub_srv.url}/auth/unlock",
                        body={"token": "op-secret-token", "actor": "jack"},
                    )
                    self.assertEqual(st_unlock, 200)
                    set_cookie = unlock_hdrs.get("set-cookie", unlock_hdrs.get("Set-Cookie", ""))
                    self.assertIn("hermes_session=", set_cookie)
                    self.assertIn("HttpOnly", set_cookie)

                    st_sub, sub_body, _ = _http_json(
                        "POST",
                        f"{hub_srv.url}/jobs/submit",
                        body={"project": "Agent-PMO", "node_id": "surface", "action": "file_write", "payload": {"k": "v"}},
                        headers=auth_headers,
                    )
                    self.assertEqual(st_sub, 200)
                    apr_id = sub_body["approval"]["approval_id"]
                    st_bot_apr, _, _ = _http_json(
                        "POST",
                        f"{hub_srv.url}/approvals/{apr_id}/approve",
                        body={"actor": "claude"},
                        headers=auth_headers,
                    )
                    self.assertEqual(st_bot_apr, 403)
                    st_hum_apr, hum_body, _ = _http_json(
                        "POST",
                        f"{hub_srv.url}/approvals/{apr_id}/approve",
                        body={"actor": "jack"},
                        headers=auth_headers,
                    )
                    self.assertEqual(st_hum_apr, 200)
                    self.assertTrue(hum_body["dispatched"])

            worker_store.close()
            hub_store.close()


if __name__ == "__main__":
    unittest.main()
