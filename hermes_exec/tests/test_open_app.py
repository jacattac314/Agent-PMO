"""Opening a program, and the short live view of its window."""
import json
import subprocess
import sys
import time
from types import SimpleNamespace

import pytest
from fastapi.testclient import TestClient
from test_exec import ORIGIN, h  # noqa: F401  (h is the shared fixture)

from hermes_exec import preview
from hermes_exec.app import create_app
from hermes_exec.commands import Config, Refused, digest, find_app

JPEG = b"\xff\xd8fake"


@pytest.fixture
def mac(h, monkeypatch):  # noqa: F811
    """The shared service, plus installed apps, a fake `open` and a fake camera that records what it was asked to show."""
    apps = h.tmp / "Applications"
    for name in ("Safari", "Google Chrome", "Notes", "Visual Studio Code", "1Password", "Microsoft Word", "Microsoft Excel"):
        (apps / f"{name}.app").mkdir(parents=True)
    (apps / "Suite" / "Deep Tool.app").mkdir(parents=True)
    (h.tools / "open").write_text(f"#!/bin/sh\necho \"$@\" >> {h.tmp}/opened.txt\n")
    (h.tools / "open").chmod(0o755)
    monkeypatch.setattr(preview, "READY_S", 0.4)
    h.apps, h.shots, h.frame = apps, [], JPEG

    def grab(app):
        h.shots.append(app)
        if isinstance(h.frame, Exception):
            raise h.frame
        return h.frame

    h.cfg = Config(**{**h.cfg.__dict__, "app_dirs": [str(apps)]})
    cookie = h.client.cookies
    h.client = TestClient(create_app(h.cfg, h.store, grab=grab), base_url=ORIGIN, headers={"Origin": ORIGIN}, cookies=cookie)

    def approve(req):
        return h.client.post(f"/v1/requests/{req['id']}/approve", json={"credential": h.key.sign(digest(req["envelope"]))})

    h.ask = lambda text: h.client.post("/v1/requests", json={"text": text}).json()
    h.approve = approve
    h.view = lambda req, **kw: h.client.get(f"/v1/requests/{req['id']}/preview", **kw)
    return h


def test_open_runs_only_the_exact_app_that_was_approved(mac):
    req = mac.ask("Open Safari.")
    envelope = json.loads(req["envelope"])
    assert envelope["argv"] == [str(mac.tools / "open"), "-a", str(mac.apps / "Safari.app")]
    assert "window" in envelope["note"], "the approval must say the window will be shown"
    assert not (mac.tmp / "opened.txt").exists()
    done = mac.approve(req).json()
    assert done["state"] == "done" and done["say"] == "Opened Safari on Mac Studio."
    assert (mac.tmp / "opened.txt").read_text() == f"-a {mac.apps / 'Safari.app'}\n"


@pytest.mark.parametrize(("spoken", "app"), [
    ("pull up Chrome", "Google Chrome"), ("launch the Notes app", "Notes"), ("open VS Code", "Visual Studio Code"),
    ("Please open up safari on my Mac.", "Safari"), ("open note", "Notes"), ("open deep tool on Mac Studio", "Deep Tool"),
])
def test_spoken_app_names(mac, spoken, app):
    assert find_app(mac.cfg, spoken)[0] == app


@pytest.mark.parametrize("spoken", [
    "open", "open safari and delete everything", "open ../../bin/sh", "open microsoft", "open https example com", "open suite",
])
def test_anything_that_is_not_one_installed_app_is_refused(mac, spoken):
    res = mac.client.post("/v1/requests", json={"text": spoken})
    assert res.status_code == 422 and "Nothing ran" in res.json()["say"]


def test_live_view_shows_that_app_then_ends_by_itself(mac):
    req = mac.ask("open safari")
    assert mac.view(req).status_code == 410, "nothing may be shown before the approval"
    mac.approve(req)
    first = mac.view(req)
    assert (first.status_code, first.content, first.headers["content-type"]) == (200, JPEG, "image/jpeg")
    assert first.headers["cache-control"] == "no-store"
    time.sleep(0.5)
    shots = len(mac.shots)
    assert mac.view(req).status_code == 410 and len(mac.shots) == shots, "no capture after the view has ended"
    assert set(mac.shots) == {str(mac.apps / "Safari.app")}
    assert [e["event"] for e in mac.store.all("SELECT event FROM audit WHERE request_id=? ORDER BY seq", req["id"])] == [
        "requested", "started", "finished", "previewed"]


def test_live_view_waits_for_a_window_but_not_forever(mac, monkeypatch):
    mac.frame = None
    req = mac.ask("open safari")
    mac.approve(req)
    assert mac.view(req).status_code == 204
    monkeypatch.setattr(preview, "MAX_S", 0)
    req = mac.ask("open safari")
    mac.approve(req)
    assert mac.view(req).status_code == 410


def test_live_view_needs_the_phone_session_and_an_open_command(mac):
    req = mac.ask("open safari")
    mac.approve(req)
    token = mac.store.issue("token", 60)
    stranger = TestClient(mac.client.app, base_url=ORIGIN)
    assert mac.view(req).status_code == 200
    assert stranger.get(f"/v1/requests/{req['id']}/preview").status_code == 401
    assert stranger.get(f"/v1/requests/{req['id']}/preview", headers={"Authorization": f"Bearer {token}"}).status_code == 401
    other = mac.ask("count")
    mac.approve(other)
    assert mac.view(other).status_code == 410


def test_password_managers_are_never_shown(mac):
    req = mac.ask("open 1Password")
    assert "not be shown" in json.loads(req["envelope"])["note"]
    assert mac.approve(req).json()["state"] == "done"
    assert mac.view(req).status_code == 410 and not mac.shots


def test_missing_permission_is_explained_and_the_app_still_opens(mac):
    mac.frame = Refused("Allow Screen Recording on the Mac.")
    req = mac.ask("open safari")
    assert mac.approve(req).json()["state"] == "done"
    res = mac.view(req)
    assert res.status_code == 422 and "Screen Recording" in res.json()["say"]


# The Mac side, with the window list and the two Apple tools replaced


@pytest.fixture
def desktop(monkeypatch, tmp_path):
    app = tmp_path / "Safari.app"
    (app / "Contents/MacOS").mkdir(parents=True)
    windows = [  # front to back: another app's window is in front, then a menu, then two of Safari's own
        {"kCGWindowOwnerPID": 7, "kCGWindowNumber": 70, "kCGWindowLayer": 0, "kCGWindowBounds": {"Width": 900, "Height": 700}},
        {"kCGWindowOwnerPID": 9, "kCGWindowNumber": 90, "kCGWindowLayer": 25, "kCGWindowBounds": {"Width": 900, "Height": 700}},
        {"kCGWindowOwnerPID": 9, "kCGWindowNumber": 91, "kCGWindowLayer": 0, "kCGWindowBounds": {"Width": 40, "Height": 20}},
        {"kCGWindowOwnerPID": 9, "kCGWindowNumber": 92, "kCGWindowLayer": 0, "kCGWindowBounds": {"Width": 900, "Height": 700}},
    ]
    d = SimpleNamespace(app=app, windows=windows, allowed=True, asked=0, calls=[], fail=False)

    def ask():
        d.asked += 1

    monkeypatch.setitem(sys.modules, "Quartz", SimpleNamespace(
        CGPreflightScreenCaptureAccess=lambda: d.allowed, CGRequestScreenCaptureAccess=ask, kCGNullWindowID=0,
        kCGWindowListOptionOnScreenOnly=1, kCGWindowListExcludeDesktopElements=16,
        CGWindowListCopyWindowInfo=lambda options, relative: d.windows))
    paths = {7: "/Applications/Messages.app/Contents/MacOS/Messages", 9: f"{app}/Contents/MacOS/Safari"}
    monkeypatch.setattr(preview, "_program_of", paths.get)

    def run(argv, **_):
        d.calls.append(argv)
        if not d.fail:
            open(argv[-1], "wb").write(JPEG)
        return subprocess.CompletedProcess(argv, int(d.fail))

    monkeypatch.setattr(preview.subprocess, "run", run)
    return d


def test_only_the_approved_apps_window_is_captured(desktop):
    assert preview.capture(str(desktop.app)) == JPEG
    assert "-l92" in desktop.calls[0]
    desktop.windows = desktop.windows[:1]
    desktop.calls.clear()
    assert preview.capture(str(desktop.app)) is None and not desktop.calls


def test_a_window_that_closes_mid_capture_gives_no_frame(desktop):
    desktop.fail = True
    assert preview.capture(str(desktop.app)) is None


def test_capture_asks_for_permission_and_captures_nothing_without_it(desktop):
    desktop.allowed = False
    with pytest.raises(Refused, match="Screen Recording"):
        preview.capture(str(desktop.app))
    assert desktop.asked == 1 and not desktop.calls
