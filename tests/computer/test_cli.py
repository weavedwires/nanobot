from __future__ import annotations

import json
from pathlib import Path

from typer.testing import CliRunner

from nanobot.cli.computer import app
from nanobot.computer.config import ComputerConfigError, load_config

runner = CliRunner()


def test_init_writes_a_config_and_prints_the_agent_snippet(tmp_path: Path) -> None:
    target = tmp_path / "computer.json"

    result = runner.invoke(app, ["init", "--config", str(target), "--workspace", str(tmp_path)])

    assert result.exit_code == 0, result.output
    assert target.exists()
    assert '"computers"' in result.output
    config = load_config(target)
    assert config.token
    assert config.token in result.output


def test_init_refuses_to_overwrite_without_force(tmp_path: Path) -> None:
    target = tmp_path / "computer.json"
    runner.invoke(app, ["init", "--config", str(target), "--workspace", str(tmp_path)])

    result = runner.invoke(app, ["init", "--config", str(target), "--workspace", str(tmp_path)])

    assert result.exit_code == 2
    assert "already exists" in result.output


def test_show_hides_the_token_by_default(tmp_path: Path) -> None:
    target = tmp_path / "computer.json"
    runner.invoke(app, ["init", "--config", str(target), "--workspace", str(tmp_path)])
    token = load_config(target).token

    result = runner.invoke(app, ["show", "--config", str(target)])

    assert result.exit_code == 0
    assert token not in result.output
    assert f"{token[:6]}…" in result.output


def test_show_can_print_the_token(tmp_path: Path) -> None:
    target = tmp_path / "computer.json"
    runner.invoke(app, ["init", "--config", str(target), "--workspace", str(tmp_path)])
    token = load_config(target).token

    result = runner.invoke(app, ["show", "--config", str(target), "--token"])

    assert token in result.output


def test_setup_dry_run_prints_the_unit(tmp_path: Path) -> None:
    target = tmp_path / "computer.json"
    runner.invoke(app, ["init", "--config", str(target), "--workspace", str(tmp_path)])

    result = runner.invoke(app, ["setup", "--config", str(target), "--dry-run"])

    assert result.exit_code == 0
    assert "ExecStart=" in result.output
    assert "WantedBy=default.target" in result.output
    assert "nanobot.computer.server" in result.output


def test_force_command_hint_pins_the_stdio_server(tmp_path: Path) -> None:
    from nanobot.computer.service import force_command_hint

    hint = force_command_hint(tmp_path / "computer.json", "/opt/venv/bin/python")

    assert "Match User" in hint
    assert "ForceCommand /opt/venv/bin/python -m nanobot.computer.server --stdio" in hint
    assert str(tmp_path / "computer.json") in hint


def test_missing_config_fails_with_a_hint(tmp_path: Path) -> None:
    result = runner.invoke(app, ["show", "--config", str(tmp_path / "absent.json")])

    assert result.exit_code == 2
    assert "computer init" in result.output


def test_daemon_rejects_a_bad_config(tmp_path: Path) -> None:
    target = tmp_path / "computer.json"
    target.write_text(json.dumps({"workspace": str(tmp_path)}), encoding="utf-8")

    try:
        load_config(target)
    except ComputerConfigError as exc:
        assert "token is required" in str(exc)
    else:  # pragma: no cover - must not load
        raise AssertionError("config without token was accepted")
