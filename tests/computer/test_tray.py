from __future__ import annotations

import sys
import time
from pathlib import Path

from nanobot.computer import tray


def wait_for(predicate, timeout: float = 5.0) -> bool:
    deadline = time.monotonic() + timeout
    while time.monotonic() < deadline:
        if predicate():
            return True
        time.sleep(0.05)
    return predicate()


def test_minimal_supervisor_runs_and_stops_a_server(monkeypatch, tmp_path: Path) -> None:
    monkeypatch.setattr(Path, "home", classmethod(lambda cls: tmp_path))
    sleep_forever = [sys.executable, "-c", "import time; time.sleep(60)"]
    supervisor = tray.Supervisor(
        config_path=tmp_path / "computer.json", server_command=sleep_forever, restart_delay=0.05
    )

    supervisor.start()
    assert wait_for(lambda: supervisor.state == "running" and supervisor.server_pid > 0)
    state = tray.read_state()
    assert state is not None and state["state"] == "running"
    assert state["server_pid"] == supervisor.server_pid
    assert (tmp_path / ".nanobot" / "logs" / "nanobot-computer.log").exists()

    supervisor.stop()
    assert wait_for(lambda: tray.read_state()["state"] == "stopped")
    assert not tray.pid_alive(supervisor.server_pid)


def test_supervisor_restarts_a_server_that_exits(monkeypatch, tmp_path: Path) -> None:
    monkeypatch.setattr(Path, "home", classmethod(lambda cls: tmp_path))
    failing = [sys.executable, "-c", "import sys; sys.exit(3)"]
    supervisor = tray.Supervisor(
        config_path=tmp_path / "computer.json", server_command=failing, restart_delay=0.05
    )

    supervisor.start()
    assert wait_for(lambda: supervisor.restarts >= 2)
    supervisor.stop()
    assert wait_for(lambda: tray.read_state()["state"] == "stopped")


def test_restart_replaces_the_server_process(monkeypatch, tmp_path: Path) -> None:
    monkeypatch.setattr(Path, "home", classmethod(lambda cls: tmp_path))
    sleep_forever = [sys.executable, "-c", "import time; time.sleep(60)"]
    supervisor = tray.Supervisor(
        config_path=tmp_path / "computer.json", server_command=sleep_forever, restart_delay=0.05
    )

    supervisor.start()
    assert wait_for(lambda: supervisor.state == "running")
    first_pid = supervisor.server_pid
    supervisor.restart()
    assert wait_for(lambda: supervisor.state == "running" and supervisor.server_pid != first_pid)
    assert supervisor.restarts == 0
    supervisor.stop()
    assert wait_for(lambda: tray.read_state()["state"] == "stopped")


def test_pid_alive_rejects_zero() -> None:
    assert tray.pid_alive(0) is False
