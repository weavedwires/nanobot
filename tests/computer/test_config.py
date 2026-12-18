from __future__ import annotations

import json
import os
from pathlib import Path

import pytest

from nanobot.computer.config import (
    DEFAULT_PORT,
    ComputerConfigError,
    init_config,
    load_config,
)


def test_init_writes_json_with_token_and_private_mode(tmp_path: Path) -> None:
    path, config = init_config(tmp_path / "computer.json", workspace=str(tmp_path))

    payload = json.loads(path.read_text(encoding="utf-8"))
    assert payload["token"] == config.token
    assert payload["workspace"] == str(tmp_path)
    assert payload["connection"]["type"] == "http"
    assert payload["connection"]["port"] == DEFAULT_PORT
    if os.name == "posix":
        assert path.stat().st_mode & 0o777 == 0o600


def test_init_refuses_to_overwrite_without_force(tmp_path: Path) -> None:
    init_config(tmp_path / "computer.json", workspace=str(tmp_path))

    with pytest.raises(ComputerConfigError):
        init_config(tmp_path / "computer.json", workspace=str(tmp_path))


def test_load_requires_a_token(tmp_path: Path) -> None:
    path = tmp_path / "computer.json"
    path.write_text(
        json.dumps({"workspace": str(tmp_path), "connection": {"type": "http", "port": 8380}}),
        encoding="utf-8",
    )

    with pytest.raises(ComputerConfigError, match="token is required"):
        load_config(path)


def test_load_reports_a_missing_file(tmp_path: Path) -> None:
    with pytest.raises(ComputerConfigError, match="nanobot computer init"):
        load_config(tmp_path / "absent.json")


def test_load_round_trips_what_init_wrote(tmp_path: Path) -> None:
    path, written = init_config(tmp_path / "computer.json", workspace=str(tmp_path), port=8390)

    loaded = load_config(path)
    assert loaded.connection.port == 8390
    assert loaded.token == written.token
    assert loaded.workspace_path == tmp_path.resolve()


def test_https_requires_certificates(tmp_path: Path) -> None:
    path, _ = init_config(tmp_path / "computer.json", workspace=str(tmp_path))
    payload = json.loads(path.read_text(encoding="utf-8"))
    payload["connection"]["type"] = "https"
    path.write_text(json.dumps(payload), encoding="utf-8")

    with pytest.raises(ComputerConfigError, match="certfile"):
        load_config(path)


def _write(tmp_path: Path, mutate) -> Path:
    path, _ = init_config(tmp_path / "computer.json", workspace=str(tmp_path))
    payload = json.loads(path.read_text(encoding="utf-8"))
    mutate(payload)
    path.write_text(json.dumps(payload), encoding="utf-8")
    return path


def test_empty_listen_is_rejected(tmp_path: Path) -> None:
    def mutate(payload):
        payload["connection"]["listen"] = "  "

    with pytest.raises(ComputerConfigError, match="listen address"):
        load_config(_write(tmp_path, mutate))


def test_port_out_of_range_is_rejected(tmp_path: Path) -> None:
    def mutate(payload):
        payload["connection"]["port"] = 70000

    with pytest.raises(ComputerConfigError, match="port out of range"):
        load_config(_write(tmp_path, mutate))


def test_missing_workspace_is_rejected(tmp_path: Path) -> None:
    def mutate(payload):
        payload["workspace"] = str(tmp_path / "absent")

    with pytest.raises(ComputerConfigError, match="workspace directory does not exist"):
        load_config(_write(tmp_path, mutate))


def test_missing_certificate_is_rejected(tmp_path: Path) -> None:
    def mutate(payload):
        payload["connection"]["type"] = "https"
        payload["connection"]["tls"] = {
            "enabled": True,
            "certfile": str(tmp_path / "absent.pem"),
            "keyfile": str(tmp_path / "absent.key"),
        }

    with pytest.raises(ComputerConfigError, match="not found"):
        load_config(_write(tmp_path, mutate))


def test_ssh_connect_needs_no_command(tmp_path: Path) -> None:
    def mutate(payload):
        payload["connection"]["type"] = "ssh"
        payload["connection"]["ssh"] = {
            "mode": "connect", "host": "bot", "user": "bot",
            "command": ["nanobot", "computer", "bridge"],
        }

    config = load_config(_write(tmp_path, mutate))

    assert config.connection.ssh.host == "bot"
    assert not hasattr(config.connection.ssh, "command")


def test_ssh_mode_must_be_known(tmp_path: Path) -> None:
    def mutate(payload):
        payload["connection"]["type"] = "ssh"
        payload["connection"]["ssh"] = {"mode": "sideways"}

    with pytest.raises(ComputerConfigError, match="listen or connect"):
        load_config(_write(tmp_path, mutate))


def test_ssh_listen_port_out_of_range_is_rejected(tmp_path: Path) -> None:
    def mutate(payload):
        payload["connection"]["type"] = "ssh"
        payload["connection"]["ssh"] = {"mode": "listen", "listen_port": 99999}

    with pytest.raises(ComputerConfigError, match="listen_port out of range"):
        load_config(_write(tmp_path, mutate))
