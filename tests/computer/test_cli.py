from __future__ import annotations

import json
from pathlib import Path

from typer.testing import CliRunner

from nanobot.cli.computer import app
from nanobot.computer.addresses import LocalAddress
from nanobot.computer.config import ComputerConfigError, load_config

runner = CliRunner()

_ADDRESSES = (
    LocalAddress("eth0", "192.168.1.100"),
    LocalAddress("eth0", "2001:db8::1"),
)


def _config(tmp_path: Path) -> Path:
    return tmp_path / "computer.json"


def test_init_http_takes_a_port(tmp_path: Path, monkeypatch) -> None:
    monkeypatch.setattr("nanobot.cli.computer.local_addresses", lambda: list(_ADDRESSES))
    target = _config(tmp_path)

    result = runner.invoke(
        app, ["host", "init", "http", "9000", "--config", str(target), "--workspace", str(tmp_path)]
    )

    assert result.exit_code == 0, result.output
    config = load_config(target)
    assert config.connection.type == "http"
    assert config.connection.port == 9000
    assert config.connection.listen == "0.0.0.0"
    assert config.token
    commands = [
        line for line in result.output.splitlines() if "client add http" in line
    ]
    assert len(commands) == 2
    assert f"http://192.168.1.100:9000 {config.token}" in commands[0]
    assert f"http://[2001:db8::1]:9000 {config.token}" in commands[1]


def test_init_http_refuses_to_overwrite(tmp_path: Path) -> None:
    target = _config(tmp_path)
    runner.invoke(app, ["host", "init", "http", "--config", str(target), "--workspace", str(tmp_path)])

    result = runner.invoke(
        app, ["host", "init", "http", "--config", str(target), "--workspace", str(tmp_path)]
    )

    assert result.exit_code == 2
    assert "already exists" in result.output


def test_init_https_writes_the_certificates(tmp_path: Path, monkeypatch) -> None:
    monkeypatch.setattr("nanobot.cli.computer.local_addresses", lambda: list(_ADDRESSES))
    target = _config(tmp_path)
    cert = tmp_path / "cert.pem"
    key = tmp_path / "key.pem"
    cert.write_text("cert")
    key.write_text("key")

    result = runner.invoke(
        app,
        ["host", "init", "https", "9443", "--config", str(target), "--workspace", str(tmp_path),
         "--certfile", str(cert), "--keyfile", str(key)],
    )

    assert result.exit_code == 0, result.output
    config = load_config(target)
    assert config.connection.type == "https"
    assert config.connection.tls.certfile == str(cert)
    commands = [
        line for line in result.output.splitlines() if "client add http" in line
    ]
    assert f"https://192.168.1.100:9443 {config.token}" in commands[0]
    assert f"https://[2001:db8::1]:9443 {config.token}" in commands[1]


def test_init_https_rejects_a_missing_certificate(tmp_path: Path) -> None:
    result = runner.invoke(
        app,
        ["host", "init", "https", "9443", "--config", str(_config(tmp_path)), "--workspace", str(tmp_path),
         "--certfile", str(tmp_path / "absent.pem"), "--keyfile", str(tmp_path / "absent.key")],
    )

    assert result.exit_code == 2


def test_init_ssh_listener_without_key_prints_hint(tmp_path: Path) -> None:
    target = _config(tmp_path)
    result = runner.invoke(
        app, ["host", "init", "ssh", "listener", "--config", str(target), "--workspace", str(tmp_path)]
    )

    assert result.exit_code == 0, result.output
    assert "authorized_keys" in result.output
    assert load_config(target).connection.ssh.mode == "listen"


def test_init_ssh_key_without_key_prints_hint() -> None:
    result = runner.invoke(app, ["host", "init", "ssh", "key"])

    assert result.exit_code == 0, result.output
    assert "authorized_keys" in result.output
    assert "plain login" in result.output


def test_init_ssh_connect_records_the_bot(tmp_path: Path, monkeypatch) -> None:
    home = tmp_path / "home"
    home.mkdir()
    monkeypatch.setenv("HOME", str(home))
    target = _config(tmp_path)

    result = runner.invoke(
        app,
        ["host", "init", "ssh", "connect", "ai-agent@bot.example:2222",
         "--config", str(target), "--workspace", str(tmp_path)],
    )

    assert result.exit_code == 0, result.output
    config = load_config(target)
    assert config.connection.ssh.mode == "connect"
    assert config.connection.ssh.host == "bot.example"
    assert config.connection.ssh.user == "ai-agent"
    assert config.connection.ssh.port == 2222
    assert not hasattr(config.connection.ssh, "command")
    assert config.connection.ssh.identity_file.startswith(str(home / ".nanobot" / "computer" / "keys"))
    assert Path(config.connection.ssh.identity_file).is_file()
    assert "dials ai-agent@bot.example:2222" in result.output
    assert "ssh-ed25519 " in result.output
    assert "client add ssh listen" in result.output


def test_init_ssh_listener_pins_a_given_key(tmp_path: Path, monkeypatch) -> None:
    home = tmp_path / "home"
    home.mkdir()
    monkeypatch.setenv("HOME", str(home))
    target = _config(tmp_path)
    key = "ssh-ed25519 AAAAC3NzaC1lZDI1NTE5AAAAITestBotKey bot@laptop"

    result = runner.invoke(
        app,
        ["host", "init", "ssh", "listener", key, "--config", str(target),
         "--workspace", str(tmp_path)],
    )

    assert result.exit_code == 0, result.output
    lines = (home / ".ssh" / "authorized_keys").read_text(encoding="utf-8").splitlines()
    assert len(lines) == 1
    assert lines[0].startswith('command="')
    gate = target.parent / "ssh-gate.sh"
    assert str(gate) in lines[0]
    assert key in lines[0]
    assert "no-pty" in lines[0]
    script = gate.read_text(encoding="utf-8")
    assert "-m nanobot.computer.server --stdio --config" in script
    assert "sftp-server" in script


def test_init_ssh_listener_rejects_a_broken_key(tmp_path: Path) -> None:
    result = runner.invoke(
        app,
        ["host", "init", "ssh", "listener", "not-a-key", "--config", str(_config(tmp_path)),
         "--workspace", str(tmp_path)],
    )

    assert result.exit_code == 2
    assert not _config(tmp_path).exists()


def test_init_ssh_key_authorizes_plain_login(tmp_path: Path, monkeypatch) -> None:
    home = tmp_path / "home"
    home.mkdir()
    monkeypatch.setenv("HOME", str(home))
    key = "ssh-ed25519 AAAAC3NzaC1lZDI1NTE5AAAAITestBotKey bot@laptop"

    result = runner.invoke(app, ["host", "init", "ssh", "key", key])

    assert result.exit_code == 0, result.output
    lines = (home / ".ssh" / "authorized_keys").read_text(encoding="utf-8").splitlines()
    assert lines == [key]
    assert "No nanobot process" in result.output


def test_init_ssh_key_rejects_a_broken_key() -> None:
    result = runner.invoke(app, ["host", "init", "ssh", "key", "not-a-key"])

    assert result.exit_code == 2


def test_init_ssh_connect_requires_the_bot(tmp_path: Path) -> None:
    result = runner.invoke(
        app,
        ["host", "init", "ssh", "connect", "--config", str(_config(tmp_path)), "--workspace", str(tmp_path)],
    )

    assert result.exit_code != 0
    assert "target" in result.output


def test_show_hides_the_token_by_default(tmp_path: Path) -> None:
    target = _config(tmp_path)
    runner.invoke(app, ["host", "init", "http", "--config", str(target), "--workspace", str(tmp_path)])
    token = load_config(target).token

    result = runner.invoke(app, ["host", "show", "--config", str(target)])

    assert result.exit_code == 0
    assert token not in result.output
    assert f"{token[:6]}…" in result.output


def test_show_can_print_the_token(tmp_path: Path) -> None:
    target = _config(tmp_path)
    runner.invoke(app, ["host", "init", "http", "--config", str(target), "--workspace", str(tmp_path)])
    token = load_config(target).token

    result = runner.invoke(app, ["host", "show", "--config", str(target), "--token"])

    assert token in result.output


def test_setup_dry_run_prints_the_unit(tmp_path: Path) -> None:
    target = _config(tmp_path)
    runner.invoke(app, ["host", "init", "http", "--config", str(target), "--workspace", str(tmp_path)])

    result = runner.invoke(app, ["host", "setup", "--config", str(target), "--dry-run"])

    assert result.exit_code == 0
    assert "ExecStart=" in result.output
    assert "WantedBy=default.target" in result.output
    assert "nanobot.computer.server" in result.output


def test_force_command_hint_pins_the_stdio_server(tmp_path: Path) -> None:
    from nanobot.computer.service import force_command_hint

    hint = force_command_hint(tmp_path / "computer.json", "/opt/venv/bin/python")

    assert hint.startswith('command="')
    assert "/opt/venv/bin/python -m nanobot.computer.server --stdio" in hint
    assert str(tmp_path / "computer.json") in hint
    assert "no-pty" in hint


def test_missing_config_fails_with_a_hint(tmp_path: Path) -> None:
    result = runner.invoke(app, ["host", "show", "--config", str(tmp_path / "absent.json")])

    assert result.exit_code == 2
    assert "computer init" in result.output


def test_daemon_rejects_a_bad_config(tmp_path: Path) -> None:
    target = _config(tmp_path)
    target.write_text(json.dumps({"workspace": str(tmp_path)}), encoding="utf-8")

    try:
        load_config(target)
    except ComputerConfigError as exc:
        assert "token is required" in str(exc)
    else:  # pragma: no cover - must not load
        raise AssertionError("config without token was accepted")
