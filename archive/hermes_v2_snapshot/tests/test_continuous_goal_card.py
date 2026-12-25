from __future__ import annotations

import os
import socket
import subprocess
import sys
import time
from pathlib import Path

from fastapi.testclient import TestClient
from playwright.sync_api import sync_playwright

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

import app_main
import checklist
import storage

ROOT_DIR = Path(__file__).resolve().parent.parent


def _free_port() -> int:
    with socket.socket() as s:
        s.bind(("127.0.0.1", 0))
        return int(s.getsockname()[1])


def _start_server(tmp_path: Path) -> tuple[subprocess.Popen[bytes], str, dict[str, str], Path]:
    projects_root = tmp_path / "Projects"
    demo_proj = projects_root / "pomodoro-app"
    demo_proj.mkdir(parents=True, exist_ok=True)
    subprocess.run(["git", "init", "-b", "main"], cwd=demo_proj, check=True, capture_output=True)
    (demo_proj / "README.md").write_text("# pomodoro-app\n", encoding="utf-8")
    (demo_proj / "index.html").write_text(
        "<!DOCTYPE html><html><body><h1>Pomodoro 25:00</h1><button>Start</button></body></html>",
        encoding="utf-8",
    )
    subprocess.run(["git", "add", "."], cwd=demo_proj, check=True, capture_output=True)
    subprocess.run(["git", "commit", "-m", "init"], cwd=demo_proj, check=True, capture_output=True)

    env = os.environ.copy()
    env["ALLOWED_PROJECT_ROOTS"] = str(projects_root)
    env["HERMES_HISTORY_FILE"] = str(tmp_path / "history.jsonl")
    env["HERMES_CHECKLIST_FILE"] = str(tmp_path / "checklists.json")
    env["HERMES_HEARTBEAT_STATE_FILE"] = str(tmp_path / "heartbeat_state.json")
    env["HERMES_DISABLE_LOCAL_PROBE"] = "1"
    env["HERMES_HEARTBEAT_PILOT_PROJECT"] = "pomodoro-app"
    env["HERMES_HEARTBEAT_SCHEDULER_ENABLED"] = "1"

    port = _free_port()
    proc = subprocess.Popen(
        [sys.executable, "-m", "uvicorn", "app_main:app", "--host", "127.0.0.1", "--port", str(port)],
        cwd=ROOT_DIR,
        env=env,
        stdout=subprocess.DEVNULL,
        stderr=subprocess.DEVNULL,
    )
    url = f"http://127.0.0.1:{port}/home"
    import urllib.request
    for _ in range(40):
        try:
            with urllib.request.urlopen(url, timeout=1) as r:
                if r.status == 200:
                    break
        except Exception:
            time.sleep(0.2)
    return proc, url, env, demo_proj


def _stop_server(proc: subprocess.Popen[bytes]) -> None:
    proc.terminate()
    try:
        proc.wait(timeout=3)
    except subprocess.TimeoutExpired:
        proc.kill()
        proc.wait()


def test_two_goals_never_share_title_state_or_count(tmp_path: Path):
    proc, url, env, _ = _start_server(tmp_path)
    old = {k: os.environ.get(k) for k in env if k.startswith(("ALLOWED_", "HERMES_"))}
    os.environ.update({k: v for k, v in env.items() if k.startswith(("ALLOWED_", "HERMES_"))})
    try:
        c1 = checklist.add_checklist_items("pomodoro-app", ["Alpha task 1"], agent="local", goal_id="goal_alpha")
        checklist.update_checklist_item(
            "pomodoro-app",
            c1["created"][0]["id"],
            status="verified",
            last_result="ok",
            test_results={"passed": True, "command": "pytest", "exit_code": 0, "test_count": 1, "commit_sha": "abc1234"},
            evidence_entry={"attempt": 1, "agents": ["local"], "review": {"approved": True, "reviewer": "claude"}},
        )
        checklist.add_checklist_items("pomodoro-app", ["Beta task 1", "Beta task 2"], agent="local", goal_id="goal_beta")

        with sync_playwright() as p:
            browser = p.chromium.launch(channel="chrome", headless=True)
            page = browser.new_page(viewport={"width": 430, "height": 932}, color_scheme="dark")
            page.goto(url, wait_until="networkidle")
            page.evaluate(
                """
                createOrUpdateGoalCard('goal_alpha', { goal: 'Add chime', stage: 'Verified', agent: 'local', running: false });
                createOrUpdateGoalCard('goal_beta', { goal: 'Add stats', stage: 'Building', agent: 'claude', running: true });
                renderAll();
                """
            )
            cards = page.locator(".goal-card")
            assert cards.count() == 2
            beta = page.locator('.goal-card[data-goal-id="goal_beta"]')
            alpha = page.locator('.goal-card[data-goal-id="goal_alpha"]')
            assert beta.locator(".goal-title").text_content() == "Add stats"
            assert alpha.locator(".goal-title").text_content() == "Add chime"
            assert beta.locator(".goal-stage").text_content() == "Building"
            assert alpha.locator(".goal-stage").text_content() == "Verified"
            assert "0/2 checks" in (beta.locator(".goal-meta-text").text_content() or "")
            assert "1/1 checks" in (alpha.locator(".goal-meta-text").text_content() or "")
            browser.close()
    finally:
        for k, v in old.items():
            os.environ.pop(k, None) if v is None else os.environ.__setitem__(k, v)
        _stop_server(proc)


def test_nothing_shows_working_when_no_process_running(tmp_path: Path):
    proc, url, env, _ = _start_server(tmp_path)
    old = {k: os.environ.get(k) for k in env if k.startswith(("ALLOWED_", "HERMES_"))}
    os.environ.update({k: v for k, v in env.items() if k.startswith(("ALLOWED_", "HERMES_"))})
    try:
        # Stale in_progress item in checklist, but NO running process in active_processes
        added = checklist.add_checklist_items("pomodoro-app", ["Stale task"], agent="local")
        checklist.update_checklist_item("pomodoro-app", added["created"][0]["id"], status="in_progress")
        with sync_playwright() as p:
            browser = p.chromium.launch(channel="chrome", headless=True)
            page = browser.new_page(viewport={"width": 430, "height": 932}, color_scheme="dark")
            page.goto(url, wait_until="networkidle")
            assert page.locator("#workLabel").text_content() == "Idle"
            assert "running" not in (page.locator("#workPill").get_attribute("class") or "")
            browser.close()
    finally:
        for k, v in old.items():
            os.environ.pop(k, None) if v is None else os.environ.__setitem__(k, v)
        _stop_server(proc)


def test_failed_or_missing_check_cannot_verify_or_enable_approve(tmp_path: Path):
    # Backend gate unit assertions
    assert app_main.evaluate_ready_for_review(
        changed_files=["index.html"], checks_passed=True, check_exit_code=None, commit_sha="a1b2c3d",
        review_approved=True, worker_agent="local", reviewer_agent="claude",
    )["ready_for_review"] is False
    assert app_main.evaluate_ready_for_review(
        changed_files=["index.html"], checks_passed=False, check_exit_code=1, commit_sha="a1b2c3d",
        review_approved=True, worker_agent="local", reviewer_agent="claude",
    )["ready_for_review"] is False
    assert app_main.evaluate_ready_for_review(
        changed_files=["index.html"], checks_passed=True, check_exit_code=0, commit_sha="a1b2c3d",
        current_commit="deadbee", review_approved=True, worker_agent="local", reviewer_agent="claude",
    )["ready_for_review"] is False
    ok_gate = app_main.evaluate_ready_for_review(
        changed_files=["index.html"], checks_passed=True, check_exit_code=0, test_count=12,
        commit_sha="a1b2c3d", current_commit="a1b2c3d", review_approved=True,
        worker_agent="local", reviewer_agent="claude",
    )
    assert ok_gate["ready_for_review"] is True
    assert ok_gate["check_summary"] == "12 tests passed, a1b2c3d"

    # UI enforcement: unverified proposal disables Approve & Merge and shows "Not tested"
    proc, url, env, demo_proj = _start_server(tmp_path)
    old = {k: os.environ.get(k) for k in env if k.startswith(("ALLOWED_", "HERMES_"))}
    os.environ.update({k: v for k, v in env.items() if k.startswith(("ALLOWED_", "HERMES_"))})
    try:
        wt_dir = tmp_path / "wt-untested"
        wt_dir.mkdir()
        (wt_dir / "index.html").write_text("<h1>Untested</h1>", encoding="utf-8")
        storage.create_proposal_record(
            proposal_id="prop_untested",
            conversation_id="default",
            project_name="pomodoro-app",
            project_path=str(demo_proj),
            branch_name="hermes/untested",
            worktree_path=str(wt_dir),
            base_commit="HEAD",
            summary="Untested change",
            diff_stat="1 file changed",
            diff_preview="",
            changed_files=["index.html"],
        )
        with sync_playwright() as p:
            browser = p.chromium.launch(channel="chrome", headless=True)
            page = browser.new_page(viewport={"width": 430, "height": 932}, color_scheme="dark")
            page.goto(url, wait_until="networkidle")
            page.wait_for_selector(".act-approve")
            assert page.locator(".act-approve").first.is_disabled() is True
            assert page.locator(".check-badge").first.text_content() == "Not tested"
            browser.close()
    finally:
        for k, v in old.items():
            os.environ.pop(k, None) if v is None else os.environ.__setitem__(k, v)
        _stop_server(proc)


def test_preview_comment_does_not_change_other_task_progress(tmp_path: Path):
    proc, url, env, demo_proj = _start_server(tmp_path)
    old = {k: os.environ.get(k) for k in env if k.startswith(("ALLOWED_", "HERMES_"))}
    os.environ.update({k: v for k, v in env.items() if k.startswith(("ALLOWED_", "HERMES_"))})
    try:
        checklist.add_checklist_items("pomodoro-app", ["Goal item 1"], agent="local", goal_id="goal_x")
        wt_dir = tmp_path / "wt-steer"
        wt_dir.mkdir()
        (wt_dir / "index.html").write_text("<h1>Preview</h1><button>Start</button>", encoding="utf-8")
        storage.create_proposal_record(
            proposal_id="prop_steer",
            conversation_id="default",
            project_name="pomodoro-app",
            project_path=str(demo_proj),
            branch_name="hermes/steer",
            worktree_path=str(wt_dir),
            base_commit="HEAD",
            summary="Preview",
            diff_stat="1 file changed",
            diff_preview="",
            changed_files=["index.html"],
        )
        with sync_playwright() as p:
            browser = p.chromium.launch(channel="chrome", headless=True)
            page = browser.new_page(viewport={"width": 430, "height": 932}, color_scheme="dark")
            page.goto(url, wait_until="networkidle")
            page.evaluate(
                """
                createOrUpdateGoalCard('goal_x', { goal: 'Add chime', stage: 'Building', agent: 'local', running: true });
                renderAll();
                """
            )
            assert "0/1 checks" in (page.locator('.goal-card[data-goal-id="goal_x"] .goal-meta-text').text_content() or "")
            # Drop a pin comment on preview -> adds steer item
            box = page.locator(".preview-pin-layer").first.bounding_box()
            assert box is not None
            page.mouse.click(box["x"] + box["width"] * 0.5, box["y"] + box["height"] * 0.5, button="right")
            page.wait_for_selector("#pinSheet.open")
            page.fill("#pinSheetInput", "Make button brighter")
            page.click("#pinSheetSend")
            page.wait_for_selector("#pinSheet:not(.open)")
            page.wait_for_timeout(300)
            # Goal X progress denominator MUST still be 0/1 checks (never 0/2!)
            assert "0/1 checks" in (page.locator('.goal-card[data-goal-id="goal_x"] .goal-meta-text').text_content() or "")
            browser.close()
    finally:
        for k, v in old.items():
            os.environ.pop(k, None) if v is None else os.environ.__setitem__(k, v)
        _stop_server(proc)


def test_schedule_setting_survives_reload(tmp_path: Path):
    proc, url, _, _ = _start_server(tmp_path)
    try:
        with sync_playwright() as p:
            browser = p.chromium.launch(channel="chrome", headless=True)
            page = browser.new_page(viewport={"width": 430, "height": 932}, color_scheme="dark")
            page.goto(url, wait_until="networkidle")
            assert page.locator("#hbToggle").is_checked() is False
            page.click("#hbToggle")
            page.wait_for_function("() => document.getElementById('hbToggle').disabled === false")
            assert page.locator("#hbToggle").is_checked() is True
            page.reload(wait_until="networkidle")
            assert page.locator("#hbToggle").is_checked() is True
            browser.close()
    finally:
        _stop_server(proc)


def test_losing_connection_shows_disconnected_not_working(tmp_path: Path):
    proc, url, _, _ = _start_server(tmp_path)
    try:
        with sync_playwright() as p:
            browser = p.chromium.launch(channel="chrome", headless=True)
            page = browser.new_page(viewport={"width": 430, "height": 932}, color_scheme="dark")
            page.goto(url, wait_until="networkidle")
            assert page.locator("#connLabel").text_content() == "Connected"
            page.route("**/heartbeat/queue*", lambda route: route.abort())
            page.evaluate("loadQueue()")
            page.wait_for_function("() => document.getElementById('connLabel').textContent === 'Disconnected'")
            assert page.locator("#workLabel").text_content() == "Disconnected"
            assert "running" not in (page.locator("#workPill").get_attribute("class") or "")
            browser.close()
    finally:
        _stop_server(proc)


def test_expanded_workstream_and_reorder_persist_across_refresh(tmp_path: Path):
    proc, url, env, _ = _start_server(tmp_path)
    old = {k: os.environ.get(k) for k in env if k.startswith(("ALLOWED_", "HERMES_"))}
    os.environ.update({k: v for k, v in env.items() if k.startswith(("ALLOWED_", "HERMES_"))})
    try:
        checklist.add_checklist_items("pomodoro-app", ["First task", "Second task"], agent="local")
        with sync_playwright() as p:
            browser = p.chromium.launch(channel="chrome", headless=True)
            page = browser.new_page(viewport={"width": 430, "height": 932}, color_scheme="dark")
            page.goto(url, wait_until="networkidle")
            page.wait_for_selector("#upNextList .task-row")
            # Expand first row and check second checkbox
            first_row = page.locator("#upNextList .task-row").first
            first_row.click()
            assert "expanded" in (first_row.get_attribute("class") or "")
            second_cb = first_row.locator(".ws-action-item input").nth(1)
            second_cb.check()
            # Trigger loadQueue() refresh -> expanded & checked state MUST stay intact
            page.evaluate("loadQueue()")
            page.wait_for_timeout(300)
            assert "expanded" in (first_row.get_attribute("class") or "")
            assert second_cb.is_checked() is True
            # Reorder in Prioritize mode -> Second task moves above First task and persists
            page.click("#prioritizeBtn")
            page.locator("#upNextList .task-row").nth(1).locator(".act-up").click()
            page.wait_for_timeout(300)
            assert page.locator("#upNextList .task-row .task-title").first.text_content() == "Second task"
            page.reload(wait_until="networkidle")
            assert page.locator("#upNextList .task-row .task-title").first.text_content() == "Second task"
            browser.close()
    finally:
        for k, v in old.items():
            os.environ.pop(k, None) if v is None else os.environ.__setitem__(k, v)
        _stop_server(proc)


def test_approval_inbox_collapses_queue_when_approval_exists(tmp_path: Path):
    proc, url, env, demo_proj = _start_server(tmp_path)
    old = {k: os.environ.get(k) for k in env if k.startswith(("ALLOWED_", "HERMES_"))}
    os.environ.update({k: v for k, v in env.items() if k.startswith(("ALLOWED_", "HERMES_"))})
    try:
        checklist.add_checklist_items("pomodoro-app", ["Queued task 1"], agent="local")
        wt_dir = tmp_path / "wt-inbox"
        wt_dir.mkdir()
        (wt_dir / "index.html").write_text("<h1>Ready</h1>", encoding="utf-8")
        storage.create_proposal_record(
            proposal_id="prop_inbox",
            conversation_id="default",
            project_name="pomodoro-app",
            project_path=str(demo_proj),
            branch_name="hermes/inbox",
            worktree_path=str(wt_dir),
            base_commit="HEAD",
            summary="Inbox test",
            diff_stat="1 file changed",
            diff_preview="",
            changed_files=["index.html"],
        )
        with sync_playwright() as p:
            browser = p.chromium.launch(channel="chrome", headless=True)
            page = browser.new_page(viewport={"width": 430, "height": 932}, color_scheme="dark")
            page.goto(url, wait_until="networkidle")
            page.wait_for_selector("#approvalList .task-row")
            assert page.locator("#queueDrawerToggle").is_visible() is True
            assert page.locator("#queueDrawer").is_visible() is False
            page.click("#queueDrawerToggle")
            assert page.locator("#queueDrawer").is_visible() is True
            browser.close()
    finally:
        for k, v in old.items():
            os.environ.pop(k, None) if v is None else os.environ.__setitem__(k, v)
        _stop_server(proc)


def test_sqlite_wal_goal_runs_and_interrupted_recovery(tmp_path: Path):
    old_hist = os.environ.get("HERMES_HISTORY_FILE")
    os.environ["HERMES_HISTORY_FILE"] = str(tmp_path / "history.jsonl")
    try:
        storage.create_goal_run_record(
            run_id="run_persist_1",
            goal_id="goal_p1",
            project="pomodoro-app",
            goal="Test SQLite persistence",
            status="running",
        )
        storage.append_goal_run_event(
            run_id="run_persist_1",
            ev_id=1,
            t=0.1,
            event="agent.delta",
            data={"agent": "local", "chars": 42},
        )
        rec = storage.get_goal_run_record("run_persist_1")
        assert rec is not None
        assert rec["status"] == "running"
        assert rec["events"][0]["event"] == "agent.delta"

        storage.recover_interrupted_runs()
        rec_after = storage.get_goal_run_record("run_persist_1")
        assert rec_after is not None
        assert rec_after["status"] == "interrupted"
    finally:
        if old_hist is None:
            os.environ.pop("HERMES_HISTORY_FILE", None)
        else:
            os.environ["HERMES_HISTORY_FILE"] = old_hist


def test_plan_project_parses_explicit_and_same_file_dependencies(tmp_path: Path):
    import heartbeat

    plan_text = (
        "- Update app_main.py health route\n"
        "- Update static/home.html header\n"
        "- Add tests in app_main.py [after: 1]\n"
        "- Verify static/home.html layout\n"
    )
    steps = heartbeat._parse_plan_steps_and_dependencies(plan_text, "fallback")
    assert len(steps) == 4
    assert steps[0][1] == []
    assert steps[1][1] == []
    assert steps[2][1] == [0]  # explicit [after: 1] + same app_main.py
    assert steps[3][1] == [1]  # same static/home.html file serialized automatically!
