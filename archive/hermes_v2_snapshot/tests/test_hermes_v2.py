from __future__ import annotations

import os
from pathlib import Path
from unittest.mock import patch

import pytest
from fastapi.testclient import TestClient

import app_main
import chat_engine
import node_agent


@pytest.fixture()
def isolated_env(tmp_path: Path, monkeypatch: pytest.MonkeyPatch):
    projects_root = tmp_path / "Projects"
    demo_proj = projects_root / "demo-app"
    demo_proj.mkdir(parents=True)
    history_file = tmp_path / "history.jsonl"

    monkeypatch.setenv("ALLOWED_PROJECT_ROOTS", str(projects_root))
    monkeypatch.setenv("HERMES_HISTORY_FILE", str(history_file))
    monkeypatch.setenv("NODE_AUTH_TOKEN", "test-secret-token-123")
    chat_engine.EXHAUSTED.clear()
    return {"projects_root": projects_root, "demo_proj": demo_proj, "history_file": history_file}


def test_health_and_ui(isolated_env):
    client = TestClient(app_main.app)
    res = client.get("/chat/health")
    assert res.status_code == 200
    body = res.json()
    assert body["status"] == "ok"
    assert body["node_auth_configured"] is True
    assert any(p["name"] == "demo-app" for p in body["projects"])

    ui = client.get("/")
    assert ui.status_code == 200
    assert "Hermes" in ui.text

    mf = client.get("/manifest.webmanifest")
    assert mf.status_code == 200
    assert mf.json()["display"] == "standalone"


def test_routing_rules():
    assert chat_engine.route_message("@claude fix bug", ["claude", "codex", "gemini"]) == (["claude"], "fix bug")
    assert chat_engine.route_message("@gpt review diff", ["claude", "codex", "gemini"]) == (["codex"], "review diff")
    assert chat_engine.route_message("@all status?", ["claude", "codex", "gemini"]) == (["claude", "codex", "gemini"], "status?")
    assert chat_engine.route_message("please review this spec", ["claude", "codex", "gemini"]) == (["codex"], "please review this spec")
    assert chat_engine.route_message("summarize recent changes", ["claude", "codex", "gemini"]) == (["gemini"], "summarize recent changes")


def test_project_root_guardrail(isolated_env, tmp_path: Path):
    outside = tmp_path / "outside"
    outside.mkdir()
    with pytest.raises(PermissionError):
        chat_engine.validate_project_path(str(outside))

    valid = chat_engine.validate_project_path(str(isolated_env["demo_proj"]))
    assert valid == isolated_env["demo_proj"].resolve()


def test_chat_send_and_quota_failover(isolated_env):
    calls: list[str] = []

    def fake_caller(agent: str, prompt: str, timeout: int, cwd: Path | None):
        calls.append(agent)
        if agent == "claude":
            return False, "claude error: weekly limit reached"
        return True, f"handled by {agent}"

    result = chat_engine.dispatch_turn(
        raw="@claude build feature",
        project=str(isolated_env["demo_proj"]),
        agent_caller=fake_caller,
        avail_override=["claude", "codex"],
    )
    assert calls == ["claude", "codex"]
    assert result["replies"][-1]["agent"] == "codex"
    assert result["replies"][-1]["ok"] is True

    client = TestClient(app_main.app)
    hist = client.get("/chat/history").json()["messages"]
    assert len(hist) == 2
    assert hist[0]["role"] == "user"
    assert hist[1]["role"] == "codex"

    assert client.delete("/chat/history").status_code == 200
    assert client.get("/chat/history").json()["messages"] == []


def test_chat_send_rejects_outside_root(isolated_env, tmp_path: Path):
    outside = tmp_path / "secret"
    outside.mkdir()
    client = TestClient(app_main.app)
    res = client.post("/chat/send", json={"message": "@claude hi", "project": str(outside)})
    assert res.status_code == 403


def test_notify_endpoint(isolated_env):
    client = TestClient(app_main.app)
    with patch("chat_engine.subprocess.run") as mock_run:
        mock_run.return_value.returncode = 0
        mock_run.return_value.stdout = ""
        mock_run.return_value.stderr = ""
        res = client.post("/chat/notify", json={"message": "hello from Mac Studio"})
    assert res.status_code == 200
    data = res.json()
    assert data["ok"] is True
    assert data["macos_notification"] is True


def test_node_agent_bearer_auth(isolated_env):
    client = TestClient(node_agent.app)
    assert client.get("/health").status_code == 401
    assert client.get("/health", headers={"Authorization": "Bearer wrong"}).status_code == 401
    ok = client.get("/health", headers={"Authorization": "Bearer test-secret-token-123"})
    assert ok.status_code == 200
    assert ok.json()["role"] == "worker-node"


def test_codex_skip_git_repo_check_and_agy_gemini_cmd(tmp_path: Path, monkeypatch: pytest.MonkeyPatch):
    monkeypatch.setenv("HERMES_CODEX_MODEL", "gpt-6.3-astra")
    non_git = tmp_path / "plain"
    non_git.mkdir()
    git_dir = tmp_path / "repo"
    (git_dir / ".git").mkdir(parents=True)

    cmd_plain = chat_engine.build_agent_cmd("codex", "/usr/bin/codex", "ping", cwd=non_git)
    assert cmd_plain == [
        "/usr/bin/codex",
        "exec",
        "--sandbox",
        "workspace-write",
        "--approve-for-me",
        "--skip-git-repo-check",
        "-m",
        "gpt-6.3-astra",
        "ping",
    ]

    cmd_repo = chat_engine.build_agent_cmd("codex", "/usr/bin/codex", "ping", cwd=git_dir)
    assert cmd_repo == [
        "/usr/bin/codex",
        "exec",
        "--sandbox",
        "workspace-write",
        "--approve-for-me",
        "-m",
        "gpt-6.3-astra",
        "ping",
    ]

    cmd_agy = chat_engine.build_agent_cmd("gemini", "/opt/homebrew/bin/agy", "ping")
    assert cmd_agy == [
        "/opt/homebrew/bin/agy",
        "--mode",
        "accept-edits",
        "--sandbox",
        "--disable-slash-commands",
        "--output-format",
        "text",
        "-p=ping",
    ]
    assert chat_engine.gemini_has_auth(tmp_path / "missing.json") is False


def test_multi_agent_mentions_and_hermes_coordination(isolated_env):
    targets, body = chat_engine.route_message(
        "@codex @gemini design and verify a webhook queue",
        avail=["claude", "codex", "gemini", "grok", "muse"],
    )
    assert targets == ["codex", "gemini"]
    assert body == "design and verify a webhook queue"

    seen: list[tuple[str, str]] = []

    def fake_caller(agent: str, prompt: str, timeout: int, cwd: Path | None):
        seen.append((agent, prompt))
        if agent == "gemini":
            return True, "Architecture: SQLite queue + exponential backoff."
        return True, "Review: add idempotency key + dead-letter table."

    # Coordinate mode: Gemini (stage 1) runs first, then hands off output to Codex (stage 3)
    res = chat_engine.dispatch_turn(
        raw="@codex @gemini design and verify a webhook queue",
        agent_caller=fake_caller,
        avail_override=["claude", "codex", "gemini", "grok", "muse"],
        mode="coordinate",
    )
    assert res["mode"] == "coordinate"
    assert [s[0] for s in seen] == ["gemini", "codex"]
    assert "Architecture: SQLite queue + exponential backoff." in seen[1][1]
    assert len(res["replies"]) == 2
    assert res["replies"][0]["agent"] == "gemini"
    assert res["replies"][1]["agent"] == "codex"

    # Parallel mode: preserves user order and does not inject handoff
    seen.clear()
    res_par = chat_engine.dispatch_turn(
        raw="compare options",
        explicit_agents=["codex", "gemini"],
        agent_caller=fake_caller,
        avail_override=["claude", "codex", "gemini"],
        mode="parallel",
    )
    assert res_par["mode"] == "parallel"
    assert [s[0] for s in seen] == ["codex", "gemini"]
    assert "Prior teammate outputs" not in seen[1][1]


def test_grok_and_muse_api_detection(monkeypatch: pytest.MonkeyPatch):
    monkeypatch.delenv("XAI_API_KEY", raising=False)
    monkeypatch.delenv("MUSE_API_KEY", raising=False)
    monkeypatch.delenv("META_API_KEY", raising=False)
    monkeypatch.delenv("OPENROUTER_API_KEY", raising=False)
    assert chat_engine.api_config_for("grok") is None
    assert chat_engine.api_config_for("muse") is None

    monkeypatch.setenv("XAI_API_KEY", "xai-demo")
    monkeypatch.setenv("MUSE_API_KEY", "meta-demo")
    assert chat_engine.api_config_for("grok")["provider"] == "xai-api"
    assert chat_engine.api_config_for("muse")["provider"] == "meta-api"

    monkeypatch.delenv("XAI_API_KEY")
    monkeypatch.delenv("MUSE_API_KEY")
    monkeypatch.setenv("OPENROUTER_API_KEY", "or-demo")
    assert chat_engine.api_config_for("grok")["provider"] == "openrouter"
    assert chat_engine.api_config_for("muse")["provider"] == "openrouter"


def test_hermes_instructions_readiness_local_and_nocache(isolated_env, monkeypatch: pytest.MonkeyPatch):
    monkeypatch.setenv("HERMES_DISABLE_LOCAL_PROBE", "1")
    client = TestClient(app_main.app)

    ui = client.get("/")
    assert ui.status_code == 200
    assert "no-store" in ui.headers.get("cache-control", "")

    instr = client.get("/hermes/instructions")
    assert instr.status_code == 200
    assert "central orchestrator" in instr.json()["instructions"].lower()

    rd = client.get("/hermes/readiness")
    assert rd.status_code == 200
    body = rd.json()
    assert body["total"] == 12
    assert len(body["checks"]) == 12

    assert chat_engine.route_message("private routine check", ["claude", "local"]) == (["local"], "private routine check")
    assert chat_engine.route_message("@local quick summary", ["local"]) == (["local"], "quick summary")


def test_async_chat_runs_endpoint(isolated_env, monkeypatch: pytest.MonkeyPatch):
    import time

    monkeypatch.setenv("HERMES_DISABLE_LOCAL_PROBE", "1")
    client = TestClient(app_main.app)
    start = client.post("/chat/runs", json={"message": "hi"})
    assert start.status_code == 200
    run_id = start.json()["run_id"]
    assert start.json()["status"] == "running"

    body = None
    for _ in range(30):
        poll = client.get(f"/chat/runs/{run_id}")
        assert poll.status_code == 200
        body = poll.json()
        if body["status"] != "running":
            break
        time.sleep(0.05)
    assert body is not None and body["status"] == "completed"
    assert body["result"]["mode"] == "direct_hermes"


def test_live_preview_route_and_traversal_guard(isolated_env):
    proj = isolated_env["demo_proj"]
    (proj / "index.html").write_text("<html><body><h1>Demo Game</h1></body></html>", encoding="utf-8")
    client = TestClient(app_main.app)

    # Preview served cleanly
    res = client.get("/preview/demo-app/")
    assert res.status_code == 200
    assert "Demo Game" in res.text

    # Health exposes preview metadata
    h = client.get("/chat/health").json()
    demo = next(p for p in h["projects"] if p["name"] == "demo-app")
    assert demo["has_preview"] is True
    assert demo["preview_url"] == "/preview/demo-app/"

    # Path traversal blocked
    assert client.get("/preview/demo-app/../../etc/passwd").status_code in (403, 404)
    assert client.get("/preview/missing-proj/").status_code == 404


def test_run_cancel_milestones_sse_and_ntfy(isolated_env, monkeypatch: pytest.MonkeyPatch):
    import threading
    import time

    monkeypatch.setenv("HERMES_DISABLE_LOCAL_PROBE", "1")
    monkeypatch.setenv("NTFY_TOPIC_URL", "https://ntfy.example/test-topic")
    monkeypatch.setenv("NTFY_TOKEN", "tk_test")

    # 1. Verify ntfy push notification hook fires cleanly
    with patch("chat_engine.subprocess.run") as mock_osa, patch("chat_engine.httpx.post") as mock_post:
        mock_osa.return_value.returncode = 0
        mock_post.return_value.status_code = 200
        out = chat_engine.send_notification("Build finished", title="Hermes", click_url="https://example.ts.net:8443")
        assert out["ntfy"] == "sent"
        assert mock_post.called
        assert mock_post.call_args.kwargs["headers"]["Authorization"] == "Bearer tk_test"

    # 2. Verify cancel endpoint stops an active run cleanly
    gate = threading.Event()

    def slow_dispatch(*args, **kwargs):
        on_milestone = kwargs.get("on_milestone")
        if on_milestone:
            on_milestone("Delegating to @gemini")
        gate.wait(timeout=5.0)
        return {"mode": "direct", "messages": [], "replies": []}

    client = TestClient(app_main.app)
    with patch("app_main.dispatch_turn", side_effect=slow_dispatch):
        start = client.post("/chat/runs", json={"message": "@gemini build app"})
        run_id = start.json()["run_id"]
        time.sleep(0.1)
        snap = client.get(f"/chat/runs/{run_id}").json()
        assert snap["milestone"] == "Delegating to @gemini"
        assert len(snap["milestones"]) >= 2

        cancelled = client.post(f"/chat/runs/{run_id}/cancel")
        assert cancelled.status_code == 200
        assert cancelled.json()["status"] == "cancelled"
        gate.set()

    # 3. Verify SSE stream emits done event for finished run
    with client.stream("GET", f"/chat/runs/{run_id}/stream") as stream:
        assert stream.status_code == 200
        chunks = "".join(stream.iter_text())
        assert "event: done" in chunks
        assert "cancelled" in chunks


def test_recommended_actions_sanitization():
    import protocol

    mc = protocol.MessageContent(
        summary="Done.",
        actions=[
            {"type": "preview", "label": "<b>Open</b> app", "url": "/preview/demo/"},
            {"type": "link", "label": "Evil", "url": "javascript:alert(1)"},
            {"type": "prompt", "label": "Run <script>x()</script>tests", "prompt": "Run <img src=x onerror=alert(1)>pytest"},
            {"type": "unknown_type", "label": "Custom", "prompt": "Do it"},
            {"type": "readiness", "label": "Fifth gets capped"},
        ],
    )
    assert len(mc.actions) == 4
    assert mc.actions[0] == {"type": "preview", "label": "Open app", "url": "/preview/demo/"}
    assert mc.actions[1]["url"] == "#blocked-unsafe-url"
    assert "<script>" not in mc.actions[2]["label"]
    assert "onerror" not in mc.actions[2]["prompt"]
    assert mc.actions[3]["type"] == "prompt"


def test_suggest_actions_project_next_steps_and_failure(isolated_env):
    proj = isolated_env["demo_proj"]
    (proj / "index.html").write_text("<h1>Hi</h1>", encoding="utf-8")
    (proj / "test_demo.py").write_text("def test_ok(): assert True\n", encoding="utf-8")
    (proj / ".git").mkdir()

    proj_actions = chat_engine.suggest_actions("Updated app.", project_dir=proj)
    assert len(proj_actions) == 3
    assert proj_actions[0]["type"] == "preview"
    assert proj_actions[0]["url"] == "/preview/demo-app/"
    assert proj_actions[1]["label"] == "Run tests"
    assert proj_actions[2]["label"] == "Review git diff"

    extracted = chat_engine.suggest_actions(
        "Summary complete.\n\nNext steps:\n- Add dark mode toggle\n- Benchmark latency: run load test\n",
        project_dir=None,
    )
    assert len(extracted) == 2
    assert extracted[0]["type"] == "prompt"
    assert extracted[0]["label"] == "Add dark mode toggle"
    assert extracted[1]["label"] == "Benchmark latency"

    fail_actions = chat_engine.suggest_actions(
        "Unavailable",
        failed=True,
        failed_agents=["gemini"],
        avail_pool=["gemini", "local", "codex"],
    )
    assert fail_actions[0]["label"] == "Retry with @local"
    assert fail_actions[1]["type"] == "readiness"

    long_text = " ".join(["word"] * 25)
    fallback_actions = chat_engine.suggest_actions(long_text)
    assert [a["label"] for a in fallback_actions] == ["Summarize concisely", "Next concrete step"]


def test_greeting_and_dispatch_include_recommended_actions(isolated_env):
    res = chat_engine.dispatch_turn(raw="hi", avail_override=["gemini"])
    actions = res["message"]["content"]["actions"]
    assert [a["type"] for a in actions] == ["practice", "readiness"]

    proj = isolated_env["demo_proj"]
    (proj / "index.html").write_text("<h1>Game</h1>", encoding="utf-8")

    def ok_caller(agent: str, prompt: str, timeout: int, cwd: Path | None):
        return True, "Implemented game loop."

    res2 = chat_engine.dispatch_turn(
        raw="@gemini update game",
        project=str(proj),
        agent_caller=ok_caller,
        avail_override=["gemini"],
    )
    acts2 = res2["messages"][-1]["content"]["actions"]
    assert any(a["type"] == "preview" and a["url"] == "/preview/demo-app/" for a in acts2)


def test_debate_exchange(isolated_env):
    prompts_by_stage: list[tuple[str, str]] = []

    def reply(agent, prompt, timeout, cwd):
        prompts_by_stage.append((agent, prompt))
        if "Stage 1 (Independent Proposal)" in prompt:
            if agent == "codex":
                return True, "Proposal: Static card grid with keyboard nav. Low cost, fast ship."
            return True, "Proposal: Search-first hero with live filter. Higher impact, moderate effort."
        if "Stage 2 (Cross-Examination)" in prompt:
            if agent == "codex":
                return True, "Live filter adds state complexity; verify empty-state handling."
            return True, "Static grid misses search discoverability for returning users."
        if "Stage 3 (Rank Alternatives)" in prompt:
            return True, (
                "Proposal @codex: Impact: 3, Feasibility: 5, Effort: 5, Risk: 4, Evidence: 4\n"
                "Proposal @gemini: Impact: 5, Feasibility: 4, Effort: 3, Risk: 4, Evidence: 5\n"
                "Shared scores."
            )
        if "Stage 4 (Revise)" in prompt:
            return True, f"Revised @{agent}: Add search filter with static fallback."
        return True, "ok"

    payload = app_main.SendRequest(message="Design the home page", agents=["codex", "gemini"], mode="debate")
    result = chat_engine.dispatch_turn(
        raw=payload.message, explicit_agents=payload.agents, mode=payload.mode,
        avail_override=payload.agents, agent_caller=reply,
    )
    # Stage 1 prompts must be blind (neither sees the other's proposal)
    stage1 = [(a, p) for a, p in prompts_by_stage if "Stage 1 (Independent Proposal)" in p]
    assert len(stage1) == 2
    assert all("Proposal @" not in p for _, p in stage1)
    # Verdict produced with winner, 5-criteria scorecard, unresolved risks, and next task
    verdict = result["verdict"]
    assert verdict["winner"] == "codex"
    assert verdict["rounds"] == 2
    assert verdict["early_stopped"] is False
    assert verdict["scorecard"]["codex"]["total"] == 21.0
    assert verdict["scorecard"]["gemini"]["total"] == 21.0
    # Single verdict message with expandable debate evidence below it
    assert len(result["messages"]) == 1
    assert result["messages"][0]["sender"] == "hermes"
    assert "**Proposed**" in result["messages"][0]["content"]["summary"]
    assert "**Decision made based off evidence**" in result["messages"][0]["content"]["summary"]
    assert "Next executable task:" in result["messages"][0]["content"]["summary"]
    assert len(result["messages"][0]["execution"]["evidence"]) == 8


def test_debate_limits(isolated_env, monkeypatch):
    opts = dict(mode="debate", avail_override=["codex", "gemini", "local"])
    with pytest.raises(ValueError):
        chat_engine.dispatch_turn(raw="@codex hello", **opts)

    # Early stop when all agents return NO_OBJECTION in Stage 2 (skips Stage 4)
    seen_stages: list[str] = []

    def converge_reply(agent, prompt, timeout, cwd):
        seen_stages.append(prompt)
        if "Stage 1" in prompt:
            return True, f"Strongest proposal from @{agent}: use SQLite WAL."
        if "Stage 2" in prompt:
            return True, "NO_OBJECTION: proposals align on SQLite WAL."
        if "Stage 3" in prompt:
            return True, (
                "Proposal @codex: Impact: 5, Feasibility: 5, Effort: 4, Risk: 5, Evidence: 5\n"
                "Proposal @gemini: Impact: 4, Feasibility: 5, Effort: 4, Risk: 5, Evidence: 4\n"
                "Proposal @local: Impact: 4, Feasibility: 4, Effort: 4, Risk: 5, Evidence: 4"
            )
        return True, "Should not run Stage 4"

    # Supports 3 selected agents + early stop
    res_early = chat_engine.dispatch_turn(
        raw="@codex @gemini @local choose storage", agent_caller=converge_reply, **opts
    )
    assert res_early["verdict"]["early_stopped"] is True
    assert res_early["verdict"]["rounds"] == 1
    assert not any("Stage 4 (Revise)" in p for p in seen_stages)

    # Cancellation mid-debate aborts cleanly without fabricating a verdict
    import threading
    cancel_ev = threading.Event()
    cancel_ev.set()
    res_cancel = chat_engine.dispatch_turn(
        raw="@codex @local choose storage", agent_caller=converge_reply, cancel_event=cancel_ev, **opts
    )
    assert "verdict" not in res_cancel

    # Failure in Stage 1 stops cleanly without fabricating a verdict
    def fail_reply(agent, prompt, timeout, cwd):
        if agent == "gemini":
            return False, "rate limit exceeded"
        return True, "Proposal from codex."

    res_fail = chat_engine.dispatch_turn(raw="@codex @gemini discuss", agent_caller=fail_reply, **opts)
    assert not res_fail["verification"]["verified"]
    assert "verdict" not in res_fail
    assert res_fail["messages"][-1]["sender"] == "hermes"
    assert res_fail["messages"][-1]["message_type"] == "blocker"

    # Qwen3 30B preference & local-only privacy guard
    class FakeResp:
        status_code = 200

        def json(self):
            return {"models": [{"name": "qwen3-vl:8b-instruct"}, {"name": "qwen3:30b"}]}

    monkeypatch.delenv("HERMES_DISABLE_LOCAL_PROBE", raising=False)
    monkeypatch.delenv("LOCAL_MODEL", raising=False)
    monkeypatch.setattr(chat_engine.httpx, "get", lambda *a, **kw: FakeResp())
    cfg = chat_engine.detect_local_llm()
    assert cfg is not None and cfg["model"] == "qwen3:30b"

    hist = [
        {"sender": "local", "text": "secret local-only note"},
        {"sender": "user", "text": "public question"},
    ]
    assert len(chat_engine._filter_history_for_agent(hist, "claude")) == 1
    assert len(chat_engine._filter_history_for_agent(hist, "local")) == 2


def test_fts5_search_transcripts_and_checklists(isolated_env):
    import checklist

    chat_engine.append_history("user", "Investigate SQLite WAL checkpoint latency", project=str(isolated_env["demo_proj"]))
    checklist.add_checklist_items("demo-app", ["Benchmark WAL checkpoint"], agent="codex")

    client = TestClient(app_main.app)
    res = client.get("/search", params={"q": "WAL checkpoint", "project": "demo-app"})
    assert res.status_code == 200
    data = res.json()
    assert len(data["messages"]) >= 1
    assert len(data["checklists"]) >= 1
    assert any("Benchmark WAL checkpoint" in c["title"] for c in data["checklists"])


def test_voice_endpoint_transcribes_and_cleans_temp_file(isolated_env, monkeypatch):
    import voice

    observed_paths = []

    def fake_transcribe(path: str, model: str):
        observed_paths.append(Path(path))
        assert Path(path).exists()
        return {"text": "Check status of demo-app"}

    res = voice.transcribe_audio_bytes(b"RIFFfakewav", filename="clip.wav", transcriber=fake_transcribe)
    assert res["transcript"] == "Check status of demo-app"
    assert observed_paths and not observed_paths[0].exists()

    # Endpoint wiring through dispatch_turn
    monkeypatch.setattr(
        voice,
        "transcribe_audio_bytes",
        lambda data, filename="voice.webm": {"transcript": "Hello Hermes", "model": "mock-mlx", "duration_ms": 5},
    )
    client = TestClient(app_main.app)
    r = client.post("/chat/voice", content=b"fake-audio-bytes", headers={"x-filename": "note.webm"})
    assert r.status_code == 200
    assert r.json()["voice"]["transcript"] == "Hello Hermes"


def test_parallel_checklist_execution(isolated_env):
    import checklist

    checklist.add_checklist_items("demo-app", ["Build module A", "Build module B"], agent="codex")

    res = checklist.run_parallel_checklist_items(
        "demo-app",
        max_parallel=2,
        avail_override=["codex", "gemini"],
        agent_caller=lambda agent, *_: (True, f"Completed by @{agent}. 2 passed"),
        test_runner=lambda *_: {"ok": True, "summary": "2 passed", "output": "2 passed"},
        reviewer=lambda *_: {"approved": True, "reason": "Verified"},
    )
    assert res["started"] == 2
    assert res["done"] is True
    assert all(r["status"] == "verified" for r in res["results"])


def test_local_first_escalation_on_retry(isolated_env):
    import checklist

    added = checklist.add_checklist_items("demo-app", ["Implement caching layer"], agent="auto")
    item_id = added["created"][0]["id"]
    called_agents = []
    test_calls = {"n": 0}

    def fake_caller(agent, prompt, timeout, cwd):
        called_agents.append(agent)
        return True, f"Attempt by @{agent}. 1 passed"

    def fake_tests(project_dir, item):
        test_calls["n"] += 1
        if test_calls["n"] == 1:
            return {"ok": False, "summary": "0 passed, 1 failed", "output": "AssertionError in cache"}
        return {"ok": True, "summary": "2 passed", "output": "2 passed"}

    res = checklist.run_checklist_item(
        "demo-app",
        item_id,
        avail_override=["local", "claude"],
        agent_caller=fake_caller,
        test_runner=fake_tests,
        reviewer=lambda item, turn, tr: {
            "approved": bool(tr and tr.get("ok")),
            "reason": "Verified" if (tr and tr.get("ok")) else "Tests failed",
        },
        local_first=True,
        update_card=False,
    )
    assert called_agents == ["local", "claude"]
    assert res["item"]["status"] == "verified"


def test_plan_project_from_spec_and_build_endpoint(isolated_env, monkeypatch):
    import heartbeat

    def fake_caller(agent, prompt, timeout, cwd):
        if "Stage 1" in prompt or "Break this project specification" in prompt:
            return True, "- Create SQLite schema\n- Add API endpoint\n- Add unit tests"
        return True, f"Done by @{agent}. 1 passed"

    res = heartbeat.plan_project_from_spec(
        "demo-app",
        "Build a tiny note service",
        local_first=True,
        max_parallel=2,
        avail_override=["local"],
        agent_caller=fake_caller,
        test_runner=lambda *_: {"ok": True, "summary": "1 passed", "output": "1 passed"},
        reviewer=lambda *_: {"approved": True, "reason": "Verified"},
    )
    assert res["added_count"] == 3
    assert res["execution"]["started"] == 2
    assert all(r["status"] == "verified" for r in res["execution"]["results"])

    monkeypatch.setattr(
        heartbeat,
        "plan_project_from_spec",
        lambda project, spec, **kw: {"project": project, "local_first": kw["local_first"], "added_count": 2},
    )
    client = TestClient(app_main.app)
    r = client.post("/projects/demo-app/build", json={"spec": "Build CLI", "local_first": True, "max_parallel": 2})
    assert r.status_code == 200
    assert r.json()["added_count"] == 2


def test_autopopulate_checklist_with_local_and_heartbeat_next_task(isolated_env):
    import checklist

    # Empty checklist auto-populates via @local (fallback or mocked)
    pop = checklist.auto_populate_checklist_if_empty(
        "demo-app",
        avail_override=["local"],
        agent_caller=lambda *_: (True, "- Add CLI flag\n- Add unit tests\n- Update docs"),
    )
    assert pop["populated"] is True
    assert len(pop["created"]) == 3
    assert all(i["agent"] == "local" for i in pop["items"])

    client = TestClient(app_main.app)
    hb = client.get("/projects/demo-app/heartbeat")
    assert hb.status_code == 200
    assert hb.json()["next_task"] == "Add CLI flag"


def test_cross_project_heartbeat_queue_reorder_and_autoseed(isolated_env):
    import checklist

    # Empty workspace auto-seeds via GET /heartbeat/queue?auto_seed=true
    client = TestClient(app_main.app)
    with patch.object(checklist, "available_agents", return_value=[]):
        res = client.get("/heartbeat/queue", params={"auto_seed": "true"})
    assert res.status_code == 200
    tasks = res.json()["tasks"]
    assert len(tasks) == 3

    # Reorder persists new priority
    reversed_order = [{"project": t["project"], "id": t["id"]} for t in reversed(tasks)]
    r_re = client.post("/heartbeat/queue/reorder", json={"order": reversed_order})
    assert r_re.status_code == 200
    new_tasks = r_re.json()["tasks"]
    assert new_tasks[0]["id"] == tasks[-1]["id"]

    # Hermes @local prioritization endpoint
    ranked = checklist.prioritize_all_tasks_with_hermes(
        avail_override=["local"],
        agent_caller=lambda *_: (True, f"{tasks[1]['project']}::{tasks[1]['id']}\n{tasks[0]['project']}::{tasks[0]['id']}"),
    )
    assert ranked[0]["id"] == tasks[1]["id"]


def test_home_landing_page(isolated_env):
    client = TestClient(app_main.app)
    r = client.get("/home")
    assert r.status_code == 200
    assert "Prioritized tasks" in r.text
    assert "Hourly schedule" in r.text
    assert "/chat/events" in r.text

    q = client.get("/heartbeat/queue", params={"auto_seed": "false"})
    assert q.status_code == 200
    assert "verified" in q.json()
    assert "pending_proposals" in q.json()


def test_goal_clarify_and_launch(isolated_env, monkeypatch):
    import heartbeat

    c = heartbeat.clarify_goal("Build a CLI timer", project_name="demo-app", avail_override=[])
    assert len(c["questions"]) == 5
    assert "(Recommended)" in c["questions"][0]["options"][0]

    monkeypatch.setattr(
        heartbeat,
        "plan_project_from_spec",
        lambda project, spec, **kw: {"project": project, "added_count": 3, "local_first": kw["local_first"]},
    )
    client = TestClient(app_main.app)
    r1 = client.post("/goals/clarify", json={"goal": "Build a CLI timer", "project": "demo-app"})
    assert r1.status_code == 200
    assert len(r1.json()["questions"]) >= 2

    r2 = client.post("/goals/launch", json={"goal": "Build a CLI timer", "project": "demo-app", "skipped": True})
    assert r2.status_code == 200
    assert r2.json()["added_count"] == 3


def test_auto_onboarding_worktree_preview_and_hold_to_comment(isolated_env):
    import checklist
    import project_checks
    import storage

    # 1. Zero-friction onboarding & auto-detected pytest checks
    new_proj = checklist.ensure_project_ready("brand-new-app")
    assert new_proj.is_dir() and (new_proj / ".git").is_dir()
    (new_proj / "tests").mkdir()
    detected = project_checks.auto_detect_checks(new_proj)
    assert detected and "pytest" in detected[0][0]

    # 2. Worktree-aware Live Preview (?proposal_id=...)
    wt_dir = isolated_env["projects_root"] / "wt-preview-test"
    wt_dir.mkdir()
    (wt_dir / "index.html").write_text("<h1>Worktree Preview</h1>", encoding="utf-8")
    prop = storage.create_proposal_record(
        proposal_id="prop_test_1",
        conversation_id="default",
        project_name="demo-app",
        project_path=str(isolated_env["demo_proj"]),
        branch_name="hermes/preview-test",
        worktree_path=str(wt_dir),
        base_commit="HEAD",
        summary="Test worktree preview",
        diff_stat="1 file changed",
        diff_preview="",
        changed_files=["index.html"],
    )
    client = TestClient(app_main.app)
    r_prev = client.get(f"/preview/demo-app/?proposal_id={prop['id']}")
    assert r_prev.status_code == 200
    assert "Worktree Preview" in r_prev.text

    # 3. Hold-to-Comment steering endpoint
    r_steer = client.post(
        "/projects/demo-app/steer",
        json={"comment": "Make header emerald", "proposal_id": prop["id"], "x_pct": 42.5, "y_pct": 18.0},
    )
    assert r_steer.status_code == 200
    body = r_steer.json()
    assert body["comment"]["x_pct"] == 42.5
    assert body["task"]["title"] == "Make header emerald"

    r_list = client.get("/projects/demo-app/steer")
    assert r_list.status_code == 200
    assert len(r_list.json()["comments"]) == 1


def test_chat_send_node_id_forwarding(isolated_env, monkeypatch):
    from fastapi.testclient import TestClient

    nodes = [
        {"id": "studio", "name": "Mac Studio", "role": "hub", "local": True, "url": "http://127.0.0.1:8765"},
        {"id": "macbook", "name": "MacBook", "role": "worker", "local": False, "url": "http://macbook.local:8766"},
    ]
    monkeypatch.setattr(app_main, "load_nodes", lambda: nodes)
    monkeypatch.setenv("NODE_AUTH_TOKEN", "worker-secret-token")

    client = TestClient(app_main.app)

    # Unknown node returns 404
    r_missing = client.post("/chat/send", json={"message": "hello", "node_id": "unknown-node"})
    assert r_missing.status_code == 404

    # Remote worker forwards with Bearer token and tags node_id
    captured = {}

    class FakeResp:
        status_code = 200
        text = "{}"

        def json(self):
            return {"ok": True, "replies": [{"agent": "claude", "text": "from worker"}]}

    def fake_post(url, headers=None, json=None, timeout=None):
        captured["url"] = url
        captured["headers"] = headers
        captured["json"] = json
        return FakeResp()

    monkeypatch.setattr(app_main.httpx, "post", fake_post)
    r_worker = client.post("/chat/send", json={"message": "run tests", "project": "demo", "node_id": "macbook"})
    assert r_worker.status_code == 200
    assert r_worker.json()["node_id"] == "macbook"
    assert captured["url"] == "http://macbook.local:8766/chat/send"
    assert captured["headers"]["Authorization"] == "Bearer worker-secret-token"
    assert captured["json"] == {"message": "run tests", "project": "demo", "timeout": 120}

    # Unreachable worker returns 503
    def fail_post(*args, **kwargs):
        raise app_main.httpx.ConnectError("connection refused")

    monkeypatch.setattr(app_main.httpx, "post", fail_post)
    r_down = client.post("/chat/send", json={"message": "ping", "node_id": "macbook"})
    assert r_down.status_code == 503
