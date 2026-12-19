from __future__ import annotations

import subprocess
import sys
from pathlib import Path

import pytest

from nanobot.computer import service

systemd_only = pytest.mark.skipif(sys.platform == "win32", reason="systemd user services are Linux-only")


def test_render_unit_points_at_the_config_and_interpreter(tmp_path: Path) -> None:
    config_path = tmp_path / "computer.json"

    unit = service.render_unit(
        config_path=config_path, python="/opt/venv/bin/python", name="nanobot-computer"
    )

    assert "ExecStart=\"/opt/venv/bin/python\" -m nanobot.computer.server --config " in unit
    assert str(config_path) in unit
    assert "Restart=on-failure" in unit
    assert "WantedBy=default.target" in unit


@systemd_only
def test_unit_path_lives_in_the_user_systemd_directory(monkeypatch, tmp_path: Path) -> None:
    monkeypatch.setattr(Path, "home", classmethod(lambda cls: tmp_path))

    assert service.unit_path() == tmp_path / ".config" / "systemd" / "user" / "nanobot-computer.service"


@systemd_only
def test_install_writes_the_unit_and_enables_it(monkeypatch, tmp_path: Path) -> None:
    monkeypatch.setattr(Path, "home", classmethod(lambda cls: tmp_path))
    calls: list[tuple[str, ...]] = []

    def fake_run(args, capture_output=True, text=True):
        calls.append(tuple(args))
        return subprocess.CompletedProcess(args, 0, "", "")

    monkeypatch.setattr(service.subprocess, "run", fake_run)
    monkeypatch.setattr(service.shutil, "which", lambda name: "/usr/bin/systemctl")

    target = service.install(
        config_path=tmp_path / "computer.json", python="/opt/venv/bin/python", start_now=True
    )

    assert target.exists()
    assert ("systemctl", "--user", "daemon-reload") in calls
    assert ("systemctl", "--user", "enable", "nanobot-computer.service") in calls
    assert ("systemctl", "--user", "restart", "nanobot-computer.service") in calls


@systemd_only
def test_control_reports_a_failed_start(monkeypatch) -> None:
    monkeypatch.setattr(service.shutil, "which", lambda name: "/usr/bin/systemctl")
    monkeypatch.setattr(
        service.subprocess,
        "run",
        lambda args, **kwargs: subprocess.CompletedProcess(args, 1, "", "Unit not found"),
    )

    with pytest.raises(service.ServiceError, match="Unit not found"):
        service.control("start")


@systemd_only
def test_control_status_tolerates_a_stopped_unit(monkeypatch) -> None:
    monkeypatch.setattr(service.shutil, "which", lambda name: "/usr/bin/systemctl")
    monkeypatch.setattr(
        service.subprocess,
        "run",
        lambda args, **kwargs: subprocess.CompletedProcess(args, 3, "inactive", ""),
    )

    assert service.control("status") == "inactive"


def test_control_rejects_unknown_actions(monkeypatch) -> None:
    monkeypatch.setattr(service.shutil, "which", lambda name: "/usr/bin/systemctl")

    with pytest.raises(service.ServiceError, match="unknown action"):
        service.control("explode")


@systemd_only
def test_control_fails_without_systemd(monkeypatch) -> None:
    monkeypatch.setattr(service.shutil, "which", lambda name: None)

    with pytest.raises(service.ServiceError, match="systemctl not found"):
        service.control("start")


def test_windows_run_value_points_at_the_tray_and_config(tmp_path: Path, monkeypatch) -> None:
    monkeypatch.setattr(service.sys, "platform", "win32")
    python = tmp_path / "python.exe"
    (tmp_path / "pythonw.exe").touch()

    value = service.windows_run_value(
        config_path=tmp_path / "computer.json", python=str(python), name="nanobot-computer",
    )

    assert str(tmp_path / "pythonw.exe") in value
    assert "-m nanobot.computer.tray" in value
    assert f"--config {tmp_path / 'computer.json'}" in value
    assert "--name nanobot-computer" in value


def test_install_on_windows_registers_the_tray_and_cleans_up_old_launchers(
    monkeypatch, tmp_path: Path
) -> None:
    monkeypatch.setattr(service.sys, "platform", "win32")
    monkeypatch.setattr(Path, "home", classmethod(lambda cls: tmp_path / "home"))
    monkeypatch.setenv("APPDATA", str(tmp_path / "appdata"))
    spawned: list[list[str]] = []
    registered: list[tuple[str, str]] = []
    monkeypatch.setattr(service, "_spawn_detached", lambda command: spawned.append(command))
    monkeypatch.setattr(service, "_register_run", lambda name, value: registered.append((name, value)))
    monkeypatch.setattr(service, "_unregister_run", lambda name: None)
    monkeypatch.setattr(service, "_close_tray", lambda name: False)
    stale = [
        service.legacy_vbs_path(),
        service.legacy_cmd_path(),
        service.startup_path(),
    ]
    for path in stale:
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text("old")

    target = service.install(
        config_path=tmp_path / "computer.json", python=str(tmp_path / "python.exe"), start_now=True,
    )

    assert target == tmp_path / "computer.json"
    assert registered == [(
        "nanobot-computer",
        service.windows_run_value(
            config_path=tmp_path / "computer.json", python=str(tmp_path / "python.exe"), name="nanobot-computer",
        ),
    )]
    assert "-m nanobot.computer.tray" in registered[0][1]
    assert spawned == [service.windows_command(
        config_path=tmp_path / "computer.json", python=str(tmp_path / "python.exe"), name="nanobot-computer",
    )]
    assert not any(path.exists() for path in stale)

    removed = service.uninstall()
    assert removed == service.state_file()


def test_control_on_windows_starts_stops_and_reports_status(monkeypatch) -> None:
    monkeypatch.setattr(service.sys, "platform", "win32")
    spawned: list[list[str]] = []
    closed: list[str] = []
    monkeypatch.setattr(service, "_spawn_detached", lambda command: spawned.append(command))
    monkeypatch.setattr(service, "_close_tray", lambda name: closed.append(name) or True)
    monkeypatch.setattr(service, "_windows_status", lambda name: "running (server pid 42)")

    assert service.control("status") == "running (server pid 42)"
    assert service.control("start") == "start: ok"
    assert spawned and "nanobot.computer.tray" in spawned[0]
    assert service.control("restart") == "restart: ok"
    assert closed == ["nanobot-computer"]
    assert len(spawned) == 2
    assert service.control("stop") == "stop: ok"


def test_windows_status_reports_a_live_tray(monkeypatch, tmp_path: Path) -> None:
    monkeypatch.setattr(Path, "home", classmethod(lambda cls: tmp_path))
    from nanobot.computer import tray

    monkeypatch.setattr(tray, "pid_alive", lambda pid: pid == 4242)
    tray._write_state("nanobot-computer", {
        "name": "nanobot-computer",
        "state": "running",
        "server_pid": 77,
        "tray_pid": 4242,
        "restarts": 1,
    })

    assert service._windows_status("nanobot-computer") == "running (server pid 77), restarts 1"
    monkeypatch.setattr(tray, "pid_alive", lambda pid: False)
    assert service._windows_status("nanobot-computer") == "not running (tray is gone)"
