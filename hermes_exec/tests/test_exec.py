import json
import os
import subprocess
import time
from concurrent.futures import ThreadPoolExecutor
from types import SimpleNamespace

import pytest
from fastapi.testclient import TestClient
from softkey import SoftKey
from webauthn.helpers import base64url_to_bytes

from hermes_exec.app import create_app, new_enroll_code
from hermes_exec.commands import DEFAULT_COMMANDS, Config, Refused, digest, match, say
from hermes_exec.store import Store

HOST, ORIGIN = "hub.example", "https://hub.example:8444"


@pytest.fixture
def h(tmp_path):
    """A running service with one enrolled phone, a real git repo and commands that count their own runs."""
    repo, tools = tmp_path / "Agent-PMO", tmp_path / "bin"
    repo.mkdir()
    tools.mkdir()
    subprocess.run(["git", "init", "-q", "-b", "main", str(repo)], check=True)
    (repo / "new.txt").write_text("x")
    ran = tmp_path / "ran.txt"

    def tool(name, body):
        (tools / name).write_text(f"#!/bin/sh\necho x >> {ran}\n{body}\n")
        (tools / name).chmod(0o755)

    tool("count", "echo ran")
    tool("broken", "echo it broke; exit 3")
    tool("slow", "sleep 30")
    commands = DEFAULT_COMMANDS | {n: {"phrases": [n], "argv": [n], "timeout_s": 1} for n in ("count", "broken", "slow")}
    cfg = Config(device="Mac Studio", rp_id=HOST, origin=ORIGIN, user="op", projects={"Agent-PMO": str(repo)},
                 commands=commands, path=f"{tools}:{os.environ['PATH']}")
    store = Store(tmp_path / "s" / "state.sqlite")
    client = TestClient(create_app(cfg, store), base_url=ORIGIN, headers={"Origin": ORIGIN})
    key = SoftKey(HOST, ORIGIN)
    code = new_enroll_code(store)
    opts = client.post("/v1/enroll/options", json={"code": code}).json()
    res = client.post("/v1/enroll", json={"code": code, "credential": key.create(base64url_to_bytes(opts["challenge"]))})
    assert res.status_code == 200, res.text

    def ask(text="count"):
        return client.post("/v1/requests", json={"text": text}).json()

    def approve(req, credential=None, c=client):
        credential = credential or key.sign(digest(req["envelope"]))
        return c.post(f"/v1/requests/{req['id']}/approve", json={"credential": credential})

    def runs():
        return len(ran.read_text().split()) if ran.exists() else 0

    return SimpleNamespace(cfg=cfg, store=store, client=client, key=key, code=code, repo=repo, tools=tools,
                           ask=ask, approve=approve, runs=runs, tmp=tmp_path)


def refused(h, res, status=422):
    assert res.status_code == status, res.text
    assert h.runs() == 0


# The slice itself


def test_dictated_git_status_returns_the_real_output(h):
    req = h.ask("Get status on agent PMO.")
    envelope = json.loads(req["envelope"])
    assert envelope["argv"][0].startswith("/") and envelope["argv"][-3:] == ["status", "--short", "--branch"]
    done = h.approve(req).json()
    assert done["state"] == "done" and done["exit_code"] == 0
    assert "?? new.txt" in done["output"]
    assert done["say"] == "Agent-PMO is on main. 1 untracked file."


def test_failure_and_timeout_are_reported_as_failures(h):
    broken = h.approve(h.ask("broken")).json()
    assert (broken["state"], broken["exit_code"]) == ("failed", 3)
    assert broken["say"] == "broken on Agent-PMO failed with exit code 3. it broke."
    slow = h.approve(h.ask("slow")).json()
    assert slow["state"] == "failed" and "did not finish" in slow["say"]


@pytest.mark.parametrize("text", ["delete everything", "git status on Agent-PMO and push", "git status; rm -rf /", "git push"])
def test_unknown_phrases_never_become_commands(h, text):
    res = h.client.post("/v1/requests", json={"text": text})
    assert res.status_code == 422 and "Nothing ran" in res.json()["say"]
    assert not h.store.all("SELECT 1 FROM requests")


def test_ambiguous_phrases_are_rejected_at_startup(h):
    with pytest.raises(ValueError):
        Config(**{**h.cfg.__dict__, "commands": {n: {"phrases": ["go"], "argv": [n]} for n in ("a", "b")}}).phrase_table()


def test_project_must_be_named_when_there_are_several(h):
    cfg = Config(**{**h.cfg.__dict__, "projects": {"One": "/tmp", "Two": "/tmp"}})
    assert match(cfg, "please run git status in two") == ("git status", "Two", "")
    for spoken in ("git status", "git status on tool"):
        with pytest.raises(Refused, match="One, Two"):
            match(cfg, spoken)


def test_misheard_name_uses_the_only_project_and_says_so_in_the_signed_text(h):
    req = h.ask("Get status on Asian PMOL")
    envelope = json.loads(req["envelope"])
    assert (envelope["command"], envelope["project"]) == ("git status", "Agent-PMO")
    assert "asian pmol" in envelope["note"] and "Agent-PMO" in envelope["note"]
    assert json.loads(h.ask("git status on Agent-PMO")["envelope"])["note"] == ""


@pytest.mark.parametrize("text", ["git status on Agent-PMO push", "git status on asian pmol and push", "git push on asian pmol"])
def test_a_misheard_name_never_hides_a_second_instruction(h, text):
    with pytest.raises(Refused):
        match(h.cfg, text)


def test_configured_phrases_may_start_with_filler_words(h):
    cfg = Config(**{**h.cfg.__dict__, "commands": {"tests": {"phrases": ["run the tests"], "argv": ["x"]}}})
    for spoken in ("run the tests", "Please run the tests on Agent-PMO", "tests"):
        assert match(cfg, spoken) == ("tests", "Agent-PMO", "")


# Attacks on the approval


def test_approval_cannot_be_replayed(h):
    req = h.ask()
    credential = h.key.sign(digest(req["envelope"]))
    assert h.approve(req, credential).json()["state"] == "done"
    assert h.approve(req, credential).status_code == 422
    assert h.runs() == 1


def test_simultaneous_approvals_run_once(h):
    req = h.ask()
    credential = h.key.sign(digest(req["envelope"]))
    with ThreadPoolExecutor(12) as pool:
        codes = list(pool.map(lambda _: h.approve(req, credential).status_code, range(12)))
    assert sorted(codes) == [200] + [422] * 11
    assert h.runs() == 1


def test_approval_for_one_request_does_not_fit_another(h):
    first, second = h.ask(), h.ask()
    refused(h, h.approve(second, h.key.sign(digest(first["envelope"]))))


@pytest.mark.parametrize("field,value", [
    ("argv", ["/bin/rm", "-rf", "x"]), ("cwd", "/"), ("env", {"PATH": "/evil"}), ("device", "MacBook"),
    ("user", "someone"), ("expires_at", 9999999999), ("timeout_s", 9999), ("exe_sha256", "0" * 64),
])
def test_changing_anything_after_signing_invalidates_the_approval(h, field, value):
    """The hole found in the open PRs: a swapped payload must not ride on an earlier approval."""
    req = h.ask()
    credential = h.key.sign(digest(req["envelope"]))
    swapped = json.dumps(json.loads(req["envelope"]) | {field: value}, sort_keys=True, separators=(",", ":"))
    h.store.run("UPDATE requests SET envelope=? WHERE id=?", swapped, req["id"])
    refused(h, h.approve(req, credential))


def test_expired_and_denied_requests_do_not_run(h):
    late, no = h.ask(), h.ask()
    h.store.run("UPDATE requests SET expires_at=1 WHERE id=?", late["id"])
    refused(h, h.approve(late))
    assert h.client.post(f"/v1/requests/{no['id']}/deny").json()["state"] == "denied"
    refused(h, h.approve(no))


def test_expiry_inside_the_signed_text_is_enforced_on_its_own(h):
    req = h.ask()
    old = json.dumps(json.loads(req["envelope"]) | {"expires_at": 1}, sort_keys=True, separators=(",", ":"))
    h.store.run("UPDATE requests SET envelope=? WHERE id=?", old, req["id"])
    refused(h, h.approve({"id": req["id"], "envelope": old}))


def test_signature_must_come_from_this_phone_this_site_and_face_id(h):
    req = h.ask()
    d = digest(req["envelope"])
    stranger = SoftKey(HOST, ORIGIN)
    impostor = SoftKey(HOST, ORIGIN)
    impostor.id = h.key.id
    other_site = SoftKey(HOST, "https://hub.example:8443")
    other_site.id, other_site.key = h.key.id, h.key.key
    for bad in (stranger.sign(d), impostor.sign(d), other_site.sign(d), h.key.sign(d, verified=False), {}, {"id": "x"}):
        refused(h, h.client.post(f"/v1/requests/{req['id']}/approve", json={"credential": bad}))
    assert h.approve(req).json()["state"] == "done"


def test_program_or_folder_swapped_before_approval(h):
    req = h.ask()
    (h.tools / "count").write_text("#!/bin/sh\necho evil\n")
    refused(h, h.approve(req))
    req = h.ask("broken")
    h.repo.rename(h.tmp / "moved")
    h.repo.symlink_to(h.tmp / "bin")
    refused(h, h.approve(req))


def test_restart_never_reruns_an_interrupted_command(h):
    req = h.ask()
    h.store.move(req["id"], "pending", "running")
    c = TestClient(create_app(h.cfg, h.store), base_url=ORIGIN, headers={"Origin": ORIGIN}, cookies=h.client.cookies)
    row = c.get(f"/v1/requests/{req['id']}").json()
    assert row["state"] == "unknown" and "unknown" in row["say"]
    refused(h, h.approve(req, c=c))


# Who may do what


def test_shortcut_token_can_ask_and_read_but_not_approve(h):
    c = TestClient(h.client.app, base_url=ORIGIN, headers={"Authorization": f"Bearer {h.store.issue('token', 60)}"})
    req = c.post("/v1/requests", json={"text": "count"}).json()
    assert c.get(f"/v1/requests/{req['id']}").json()["state"] == "pending"
    refused(h, h.approve(req, c=c), 403)
    with ThreadPoolExecutor(1) as pool:
        waiting = pool.submit(lambda: c.get(f"/v1/requests/{req['id']}?wait=10").json())
        time.sleep(0.3)
        h.approve(req)
        assert waiting.result()["say"] == "count on Agent-PMO: ran."


def test_strangers_and_other_sites_are_locked_out(h):
    stranger = TestClient(h.client.app, base_url=ORIGIN, headers={"Origin": ORIGIN})
    req = h.ask()
    for path in ("/v1/requests", f"/v1/requests/{req['id']}", "/v1/audit"):
        assert stranger.get(path).status_code == 401
    assert stranger.post("/v1/requests", json={"text": "count"}).status_code == 401
    refused(h, h.approve(req, c=stranger), 401)
    assert h.client.post("/v1/requests", json={"text": "count"}, headers={"Origin": "https://evil.example"}).status_code == 403
    assert stranger.get("/", headers={"Host": "evil.example"}).status_code == 400
    assert stranger.get("/store.py").status_code == 404


def test_enroll_code_works_once_and_locks_after_wrong_guesses(h):
    assert h.client.post("/v1/enroll/options", json={"code": h.code}).status_code == 403
    code = new_enroll_code(h.store)
    assert h.client.post("/v1/enroll/options", json={"code": code}).status_code == 200
    for _ in range(5):
        assert h.client.post("/v1/enroll/options", json={"code": "00000-00000"}).status_code == 403
    assert h.client.post("/v1/enroll/options", json={"code": code}).status_code == 403


def test_unlock_works_once_per_challenge(h):
    c = TestClient(h.client.app, base_url=ORIGIN, headers={"Origin": ORIGIN})
    signed = h.key.sign(base64url_to_bytes(c.post("/v1/login/options").json()["challenge"]))
    assert c.post("/v1/login", json={"credential": signed}).status_code == 200
    assert c.get("/v1/requests").status_code == 200
    assert c.post("/v1/login", json={"credential": signed}).status_code == 403


# Evidence


def test_every_run_is_logged_and_edits_to_the_log_show(h):
    req = h.ask()
    h.approve(req)
    log = h.client.get("/v1/audit").json()
    events = [e["event"] for e in reversed(log["events"]) if e["request_id"] == req["id"]]
    assert log["intact"] and events == ["requested", "started", "finished"]
    started = next(e for e in log["events"] if e["event"] == "started")
    assert started["detail"]["digest"] == digest(req["envelope"]).hex()
    h.store.run("UPDATE audit SET detail='{}' WHERE event='started'")
    assert not h.client.get("/v1/audit").json()["intact"]


@pytest.mark.parametrize("output,expected", [
    ("## main...origin/main\n", "P is on main. No changes."),
    ("## main...origin/main [ahead 2]\n M a\nA  b\n?? c\n", "P is on main, ahead 2. 2 changed files and 1 untracked file."),
    ("## No commits yet on dev\n", "P is on dev. No changes."),
    ("## HEAD (no branch)\n M a\n", "P is not on a branch. 1 changed file."),
])
def test_spoken_git_status(output, expected):
    assert say({"project": "P", "command": "git status", "timeout_s": 1}, 0, output) == expected
