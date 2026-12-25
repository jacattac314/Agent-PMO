"""Tests for remote-control/devstat.py. Run: python3 -m pytest remote-control -q"""

from __future__ import annotations

import json
import sys
from pathlib import Path

import pytest

sys.path.insert(0, str(Path(__file__).resolve().parent))
import devstat  # noqa: E402

DEVICES = {
    "devices": {
        "macbook": {"ssh": "jack@macbook", "os": "macos"},
        "surface": {"ssh": "jack@surface", "os": "windows"},
    }
}


@pytest.fixture()
def devices_file(tmp_path: Path) -> Path:
    path = tmp_path / "devices.json"
    path.write_text(json.dumps(DEVICES), encoding="utf-8")
    return path


def test_builds_fixed_read_only_command(devices_file: Path) -> None:
    devices = devstat.load_devices(devices_file)
    argv = devstat.build_command(devices, "macbook", "disk")
    assert argv[:2] == ["ssh", "-o"]
    assert "--" in argv
    assert argv[-2:] == ["jack@macbook", "df -h /"]


def test_windows_check_uses_powershell(devices_file: Path) -> None:
    argv = devstat.build_command(devstat.load_devices(devices_file), "surface", "up")
    assert argv[-1].startswith("powershell -NoProfile")


@pytest.mark.parametrize("alias,check", [("macbook", "rm"), ("nope", "up"), ("macbook", "up; rm -rf ~")])
def test_refuses_unknown_alias_or_check(devices_file: Path, alias: str, check: str) -> None:
    with pytest.raises(devstat.DevstatError):
        devstat.build_command(devstat.load_devices(devices_file), alias, check)


@pytest.mark.parametrize("target", ["-oProxyCommand=evil", "jack@-host", "jack@host;id", "", "a b"])
def test_rejects_unsafe_ssh_targets(tmp_path: Path, target: str) -> None:
    path = tmp_path / "devices.json"
    path.write_text(json.dumps({"devices": {"x": {"ssh": target, "os": "linux"}}}), encoding="utf-8")
    with pytest.raises(devstat.DevstatError):
        devstat.load_devices(path)


def test_missing_file_is_refused(tmp_path: Path) -> None:
    with pytest.raises(devstat.DevstatError):
        devstat.load_devices(tmp_path / "missing.json")


def test_main_dry_run_and_refusal(devices_file: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]) -> None:
    monkeypatch.setenv("AGENT_PMO_DEVICES", str(devices_file))
    assert devstat.main(["macbook", "up", "--dry-run"]) == 0
    assert "jack@macbook uptime" in capsys.readouterr().out
    assert devstat.main(["macbook", "reboot"]) == 2
    assert devstat.main(["list"]) == 0


def test_settings_keep_humans_in_the_loop() -> None:
    settings = json.loads((Path(devstat.HERE) / "settings.json").read_text(encoding="utf-8"))
    perms = settings["permissions"]
    assert perms["defaultMode"] == "default"
    assert perms["disableBypassPermissionsMode"] == "disable"
    assert perms["disableAutoMode"] == "disable"
    assert "Bash(ssh *)" in perms["ask"]
    # Only the fixed read-only script and tailscale status may skip the prompt.
    for rule in perms["allow"]:
        assert rule.startswith(("Bash(python3 remote-control/devstat.py", "Bash(tailscale status"))
