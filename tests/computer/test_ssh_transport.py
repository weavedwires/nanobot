from __future__ import annotations

import asyncio
import json
import os
import shlex
import sys
from pathlib import Path

import pytest

from nanobot.computer.client import ComputerUnreachableError, RemoteComputer
from nanobot.computer.config import init_config
from nanobot.config.schema import ComputerConnectionConfig

pytestmark = pytest.mark.skipif(
    sys.platform == "win32", reason="the fake ssh helper is a shell script"
)


def _fake_ssh(bin_dir: Path) -> Path:
    """An ``ssh`` that runs the forced command from FAKE_SSH_COMMAND, like sshd would.

    The real client passes no remote command; the key's ``command=`` picks it.
    """
    bin_dir.mkdir(parents=True, exist_ok=True)
    script = bin_dir / "ssh"
    script.write_text('#!/bin/sh\nexec sh -c "$FAKE_SSH_COMMAND"\n')
    script.chmod(0o755)
    return script


def _target(tmp_path: Path, monkeypatch) -> tuple[RemoteComputer, Path]:
    """A real `serve --stdio` reached through a fake ssh.

    The fake binary goes on PATH instead of patching ``shutil``: the MCP transport
    spawns its own process and resolving ``ssh`` is part of that path.
    """
    _fake_ssh(tmp_path / "bin")
    monkeypatch.setenv("PATH", f"{tmp_path / 'bin'}:{os.environ['PATH']}")

    work = tmp_path / "work"
    work.mkdir()
    cfg_path, _ = init_config(tmp_path / "computer.json", workspace=str(work))
    payload = json.loads(cfg_path.read_text(encoding="utf-8"))
    payload["connection"]["type"] = "ssh"
    payload["connection"]["ssh"] = {"mode": "listen", "listen_port": 22}
    cfg_path.write_text(json.dumps(payload), encoding="utf-8")

    forced = " ".join(
        shlex.quote(part)
        for part in (
            sys.executable, "-m", "nanobot.computer.server", "--stdio", "--config", str(cfg_path),
        )
    )
    target = RemoteComputer(
        name="box",
        timeout=20,
        connection=ComputerConnectionConfig(
            type="ssh",
            mode="connect",
            host="bot.invalid",
            user="bot",
            env={
                **os.environ,
                "PYTHONPATH": str(Path(__file__).resolve().parents[2]),
                "FAKE_SSH_COMMAND": forced,
            },
        ),
    )
    return target, work


def test_ssh_transport_checks_and_runs_tools(tmp_path: Path, monkeypatch) -> None:
    target, work = _target(tmp_path, monkeypatch)

    async def scenario() -> str:
        try:
            await target.check()
            return await target.call("exec", {"command": "pwd"})
        finally:
            await target.close()

    assert str(work.resolve()) in asyncio.run(scenario())


def test_ssh_transport_recovers_when_the_session_task_dies(tmp_path: Path, monkeypatch) -> None:
    target, work = _target(tmp_path, monkeypatch)

    async def scenario() -> str:
        try:
            await target.check()
            worker = target._worker  # noqa: SLF001
            assert worker is not None and worker.alive
            task = worker._task  # noqa: SLF001
            task.cancel()
            try:
                await task
            except asyncio.CancelledError:
                pass
            assert not worker.alive
            await target.check()
            return await target.call("exec", {"command": "pwd"})
        finally:
            await target.close()

    assert str(work.resolve()) in asyncio.run(scenario())


def test_ssh_transport_reuses_one_session(tmp_path: Path, monkeypatch) -> None:
    target, _ = _target(tmp_path, monkeypatch)

    async def scenario() -> tuple[object, object]:
        try:
            await target.call("exec", {"command": "true"})
            first = target._worker  # noqa: SLF001 - the point of the test
            await target.call("exec", {"command": "true"})
            return first, target._worker  # noqa: SLF001
        finally:
            await target.close()

    first, second = asyncio.run(scenario())
    assert first is not None
    assert first is second


def test_ssh_transport_close_is_idempotent(tmp_path: Path, monkeypatch) -> None:
    target, _ = _target(tmp_path, monkeypatch)

    async def scenario() -> None:
        await target.call("exec", {"command": "true"})
        await target.close()
        await target.close()

    asyncio.run(scenario())
    assert target._worker is None  # noqa: SLF001


def test_ssh_transport_fails_when_the_forced_command_dies(tmp_path: Path, monkeypatch) -> None:
    _fake_ssh(tmp_path / "bin")
    monkeypatch.setenv("PATH", f"{tmp_path / 'bin'}:{os.environ['PATH']}")
    target = RemoteComputer(
        name="box",
        timeout=5,
        connection=ComputerConnectionConfig(
            type="ssh", mode="connect", host="bot.invalid", user="bot",
            env={
                **os.environ,
                "FAKE_SSH_COMMAND": f"{shlex.quote(sys.executable)} -c 'raise SystemExit(3)'",
            },
        ),
    )

    with pytest.raises(ComputerUnreachableError):
        asyncio.run(target.check())


def test_ssh_transport_rejects_a_broken_configuration() -> None:
    target = RemoteComputer(
        name="box", connection=ComputerConnectionConfig(type="ssh", mode="connect"),
    )

    with pytest.raises(ComputerUnreachableError, match="host is required"):
        asyncio.run(target.check())
