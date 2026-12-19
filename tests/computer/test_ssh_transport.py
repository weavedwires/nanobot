from __future__ import annotations

import asyncio
import os
import sys
from pathlib import Path

import pytest

from nanobot.computer.client import ComputerUnreachableError, RemoteComputer
from nanobot.config.schema import ComputerConnectionConfig

pytestmark = pytest.mark.skipif(
    sys.platform == "win32", reason="the fake ssh helper is a shell script"
)


def fake_ssh(bin_dir: Path, body: str | None = None) -> Path:
    """An ``ssh`` that skips options and runs the remote command locally with sh."""
    bin_dir.mkdir(parents=True, exist_ok=True)
    script = bin_dir / "ssh"
    script.write_text(
        body
        if body is not None
        else (
            "#!/bin/sh\n"
            "while [ $# -gt 0 ]; do\n"
            "  case \"$1\" in\n"
            "    -T|-q|-4|-6) shift ;;\n"
            "    -i|-o|-p|-l|-F) shift 2 ;;\n"
            "    *) break ;;\n"
            "  esac\n"
            "done\n"
            "shift\n"
            "exec bash -c \"$*\"\n"
        ),
        encoding="utf-8",
    )
    script.chmod(0o755)
    return script


def _target(tmp_path: Path, monkeypatch) -> RemoteComputer:
    fake_ssh(tmp_path / "bin")
    monkeypatch.setenv("PATH", f"{tmp_path / 'bin'}:{os.environ['PATH']}")
    return RemoteComputer(
        name="box",
        timeout=10,
        connection=ComputerConnectionConfig(
            type="ssh", mode="connect", host="box", user="u",
        ),
    )


def test_ssh_connect_checks_and_runs_tools_without_a_worker(tmp_path: Path, monkeypatch) -> None:
    target = _target(tmp_path, monkeypatch)

    async def scenario() -> str:
        try:
            await target.check()
            result = await target.call("exec", {"command": "printf hi"})
            assert target._worker is None  # noqa: SLF001 - no MCP session over ssh
            return result
        finally:
            await target.close()

    output = asyncio.run(scenario())
    assert "hi" in output
    assert "Exit code: 0" in output


def test_ssh_connect_close_is_idempotent(tmp_path: Path, monkeypatch) -> None:
    target = _target(tmp_path, monkeypatch)

    async def scenario() -> None:
        await target.call("exec", {"command": "true"})
        await target.close()
        await target.close()

    asyncio.run(scenario())


def test_ssh_connect_check_fails_when_ssh_fails(tmp_path: Path, monkeypatch) -> None:
    fake_ssh(tmp_path / "bin", "#!/bin/sh\necho denied >&2\nexit 255\n")
    monkeypatch.setenv("PATH", f"{tmp_path / 'bin'}:{os.environ['PATH']}")
    target = RemoteComputer(
        name="box",
        timeout=5,
        connection=ComputerConnectionConfig(type="ssh", mode="connect", host="box", user="u"),
    )

    with pytest.raises(ComputerUnreachableError, match="denied"):
        asyncio.run(target.check())


def test_ssh_daemon_mode_uses_the_mcp_server_over_ssh(tmp_path: Path, monkeypatch) -> None:
    import json
    import shlex
    import sys

    from nanobot.computer.config import init_config

    bin_dir = tmp_path / "bin"
    fake_ssh(bin_dir, '#!/bin/sh\nexec sh -c "$FAKE_SSH_COMMAND"\n')
    monkeypatch.setenv("PATH", f"{bin_dir}:{os.environ['PATH']}")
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
            type="ssh", mode="connect", host="bot.invalid", user="bot", daemon=True,
            env={
                **os.environ,
                "PYTHONPATH": str(Path(__file__).resolve().parents[2]),
                "FAKE_SSH_COMMAND": forced,
            },
        ),
    )

    async def scenario() -> str:
        try:
            await target.check()
            assert target._worker is not None  # noqa: SLF001 - MCP session over the forced command
            return await target.call("exec", {"command": "pwd"})
        finally:
            await target.close()

    assert str(work.resolve()) in asyncio.run(scenario())


def test_ssh_connect_rejects_a_broken_configuration() -> None:
    target = RemoteComputer(
        name="box", connection=ComputerConnectionConfig(type="ssh", mode="connect"),
    )

    with pytest.raises(ComputerUnreachableError, match="host is required"):
        asyncio.run(target.check())
