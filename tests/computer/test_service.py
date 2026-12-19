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


def test_render_windows_launcher_points_at_config_and_interpreter() -> None:
    script = service.render_windows_launcher(
        config_path=Path("C:/Users/x/.nanobot/computer.json"), python="C:/venv/python.exe",
    )

    assert script.startswith("' nanobot computer side")
    assert 'CreateObject("WScript.Shell")' in script
    assert 'shell.Run """C:/venv/python.exe"" -m nanobot.computer.server --config ""C:/Users/x/.nanobot/computer.json""", 0, False' in script


def test_install_on_windows_writes_a_hidden_launcher_and_run_entry(
    monkeypatch, tmp_path: Path
) -> None:
    monkeypatch.setattr(service.sys, "platform", "win32")
    monkeypatch.setattr(Path, "home", classmethod(lambda cls: tmp_path / "home"))
    monkeypatch.setenv("APPDATA", str(tmp_path / "appdata"))
    spawned: list[Path] = []
    registered: list[tuple[str, str]] = []
    monkeypatch.setattr(service, "_spawn_detached", lambda launcher: spawned.append(launcher))
    monkeypatch.setattr(service, "_register_run", lambda name, value: registered.append((name, value)))
    monkeypatch.setattr(service, "_unregister_run", lambda name: None)

    target = service.install(
        config_path=tmp_path / "computer.json", python=str(tmp_path / "python.exe"), start_now=True,
    )

    assert target == tmp_path / "home" / ".nanobot" / "nanobot-computer.vbs"
    assert target.is_file()
    assert "WScript.Shell" in target.read_text(encoding="utf-8")
    assert registered == [("nanobot-computer", f'wscript.exe "{target}"')]
    assert spawned == [target]

    removed = service.uninstall()
    assert removed == target
    assert not target.exists()
