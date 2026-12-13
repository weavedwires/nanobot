from __future__ import annotations

import subprocess
import sys
from pathlib import Path

import pytest

from nanobot.computer import service

pytestmark = pytest.mark.skipif(sys.platform == "win32", reason="systemd units are Linux-only")


def test_render_unit_points_at_the_config_and_interpreter(tmp_path: Path) -> None:
    config_path = tmp_path / "computer.json"

    unit = service.render_unit(
        config_path=config_path, python="/opt/venv/bin/python", name="nanobot-computer"
    )

    assert "ExecStart=\"/opt/venv/bin/python\" -m nanobot.computer.server --config " in unit
    assert str(config_path) in unit
    assert "Restart=on-failure" in unit
    assert "WantedBy=default.target" in unit


def test_unit_path_lives_in_the_user_systemd_directory(monkeypatch, tmp_path: Path) -> None:
    monkeypatch.setattr(Path, "home", classmethod(lambda cls: tmp_path))

    assert service.unit_path() == tmp_path / ".config" / "systemd" / "user" / "nanobot-computer.service"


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


def test_control_reports_a_failed_start(monkeypatch) -> None:
    monkeypatch.setattr(service.shutil, "which", lambda name: "/usr/bin/systemctl")
    monkeypatch.setattr(
        service.subprocess,
        "run",
        lambda args, **kwargs: subprocess.CompletedProcess(args, 1, "", "Unit not found"),
    )

    with pytest.raises(service.ServiceError, match="Unit not found"):
        service.control("start")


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


def test_control_fails_without_systemd(monkeypatch) -> None:
    monkeypatch.setattr(service.shutil, "which", lambda name: None)

    with pytest.raises(service.ServiceError, match="systemctl not found"):
        service.control("start")
