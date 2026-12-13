from __future__ import annotations

import json
from pathlib import Path

from nanobot.computer.client import RemoteComputer
from nanobot.computer.config import init_config, load_config
from nanobot.config.schema import ComputerTargetConfig


def _target(**connection) -> RemoteComputer:
    return RemoteComputer.from_config(
        "box", ComputerTargetConfig.model_validate({"connection": connection})
    )


def test_http_connection_uses_the_configured_url() -> None:
    target = _target(type="http", url="http://10.0.0.5:8380/", token="t")

    assert target.validate() is None
    assert target.base_url == "http://10.0.0.5:8380"
    assert target.headers == {"Authorization": "Bearer t"}


def test_https_connection_rejects_a_plain_url() -> None:
    target = _target(type="https", url="http://10.0.0.5:8380")

    assert "not https" in (target.validate() or "")


def test_https_connection_accepts_https_url() -> None:
    assert _target(type="https", url="https://box.example:8380").validate() is None


def test_ssh_connection_requires_an_explicit_mode() -> None:
    target = _target(type="ssh", host="box", user="danya")

    assert "mode is required" in (target.validate() or "")


def test_computer_config_requires_ssh_mode(tmp_path) -> None:
    path, _ = init_config(tmp_path / "computer.json", workspace=str(tmp_path))
    payload = json.loads(path.read_text(encoding="utf-8"))
    payload["connection"]["type"] = "ssh"
    payload["connection"]["ssh"] = {}
    path.write_text(json.dumps(payload), encoding="utf-8")

    try:
        load_config(path)
    except Exception as exc:
        assert "ssh.mode is required" in str(exc)
    else:  # pragma: no cover - the config must not load
        raise AssertionError("ssh without mode was accepted")


def test_ssh_listen_needs_nothing_but_the_mode() -> None:
    target = _target(type="ssh", mode="listen")

    assert target.validate() is None
    assert target.attach_command() == ["nanobot", "computer", "attach"]


def test_ssh_listen_accepts_an_explicit_attach_command() -> None:
    target = _target(
        type="ssh", mode="listen",
        command=["/opt/venv/bin/python", "-m", "nanobot.cli", "computer", "attach"],
    )

    assert target.attach_command() == [
        "/opt/venv/bin/python", "-m", "nanobot.cli", "computer", "attach",
    ]


def test_ssh_connect_defaults_to_the_stdio_server_command() -> None:
    target = _target(type="ssh", mode="connect", host="box", user="danya")

    assert target.ssh_command()[-3:] == ["computer", "serve", "--stdio"]
    assert target.ssh_command()[target.ssh_command().index("--") + 1] == "nanobot"


def test_ssh_env_is_forwarded_to_the_transport() -> None:
    target = _target(
        type="ssh", mode="connect", host="box", user="danya",
        env={"PYTHONPATH": "/srv/nanobot"},
    )

    assert target.validate() is None
    assert target._stdio_params().env == {"PYTHONPATH": "/srv/nanobot"}  # noqa: SLF001


def test_ssh_connection_runs_mcp_over_ssh_stdio() -> None:
    target = _target(type="ssh", mode="connect", host="box", user="danya", port=2222)

    assert target.validate() is None
    command = target.ssh_command()
    assert Path(command[0]).name.lower().startswith("ssh")
    assert "danya@box" in command
    assert command[command.index("-p") + 1] == "2222"


def test_ssh_alias_needs_no_user_or_port() -> None:
    """A ~/.ssh/config alias carries its own HostName, User and IdentityFile."""
    target = _target(type="ssh", mode="connect", host="ru1")

    assert target.validate() is None
    command = target.ssh_command()
    assert "ru1" in command
    assert "-p" not in command
    assert not any("@" in part for part in command)
    assert command[command.index("--") + 1:] == ["nanobot", "computer", "serve", "--stdio"]
    assert "127.0.0.1" not in " ".join(command)


def test_ssh_command_uses_a_custom_daemon_command() -> None:
    target = _target(
        type="ssh", mode="connect", host="box", user="danya",
        command=["/opt/nanobot/.venv/bin/python", "-m", "nanobot.computer.server", "--stdio"],
    )

    assert target.ssh_command()[-2:] == ["nanobot.computer.server", "--stdio"]
    assert "/opt/nanobot/.venv/bin/python" in target.ssh_command()


def test_computer_config_accepts_ssh_listen(tmp_path) -> None:
    path, _ = init_config(tmp_path / "computer.json", workspace=str(tmp_path))
    payload = json.loads(path.read_text(encoding="utf-8"))
    payload["connection"]["type"] = "ssh"
    payload["connection"]["ssh"] = {"mode": "listen", "listen_port": 22}
    path.write_text(json.dumps(payload), encoding="utf-8")

    config = load_config(path)

    assert config.connection.type == "ssh"
    assert config.connection.ssh.mode == "listen"


def test_daemon_config_rejects_unknown_transport(tmp_path) -> None:
    path, _ = init_config(tmp_path / "computer.json", workspace=str(tmp_path))
    payload = json.loads(path.read_text(encoding="utf-8"))
    payload["connection"]["type"] = "carrier-pigeon"
    path.write_text(json.dumps(payload), encoding="utf-8")

    try:
        load_config(path)
    except Exception as exc:
        assert "http, https or ssh" in str(exc)
    else:  # pragma: no cover - the config must not load
        raise AssertionError("unknown transport was accepted")
