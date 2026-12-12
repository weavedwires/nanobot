from __future__ import annotations

import json
from pathlib import Path

from typer.testing import CliRunner

from nanobot.cli.computer import app
from nanobot.config.loader import load_config

runner = CliRunner()


def _agent_config(tmp_path: Path) -> Path:
    """A minimal agent config: add/list/remove must leave everything else intact."""
    path = tmp_path / "config.json"
    path.write_text(
        json.dumps(
            {
                "agents": {"defaults": {"model": "test"}},
                "channels": {},
                "tools": {"mcpServers": {"demo": {"command": "true"}}},
            },
            indent=2,
        ),
        encoding="utf-8",
    )
    return path


def _machines(path: Path) -> dict:
    return json.loads(path.read_text(encoding="utf-8"))["tools"]["computers"]


def test_add_http_registers_the_machine(tmp_path: Path) -> None:
    config = _agent_config(tmp_path)

    result = runner.invoke(
        app, ["client", "add", "http", "box", "http://10.0.0.5:8380", "--token", "t", "-c", str(config)]
    )

    assert result.exit_code == 0, result.output
    machine = _machines(config)["box"]
    assert machine["connection"]["type"] == "http"
    assert machine["connection"]["url"] == "http://10.0.0.5:8380"
    assert machine["connection"]["token"] == "t"
    assert machine["timeout"] == 10.0


def test_add_http_detects_https(tmp_path: Path) -> None:
    config = _agent_config(tmp_path)

    runner.invoke(app, ["client", "add", "http", "box", "https://box:8380", "-c", str(config)])

    assert _machines(config)["box"]["connection"]["type"] == "https"


def test_add_ssh_connect_registers_the_dialing_side(tmp_path: Path) -> None:
    config = _agent_config(tmp_path)

    result = runner.invoke(
        app,
        ["client", "add", "ssh", "connect", "laptop", "--host", "192.168.1.50", "--user", "danya",
         "--ssh-port", "2222", "-c", str(config)],
    )

    assert result.exit_code == 0, result.output
    connection = _machines(config)["laptop"]["connection"]
    assert connection["mode"] == "connect"
    assert connection["host"] == "192.168.1.50"
    assert connection["port"] == 2222


def test_add_ssh_listen_registers_the_listening_side(tmp_path: Path) -> None:
    config = _agent_config(tmp_path)

    result = runner.invoke(app, ["client", "add", "ssh", "listen", "phone", "-c", str(config)])

    assert result.exit_code == 0, result.output
    assert _machines(config)["phone"]["connection"]["mode"] == "listen"


def test_add_keeps_the_rest_of_the_config(tmp_path: Path) -> None:
    config = _agent_config(tmp_path)

    runner.invoke(app, ["client", "add", "http", "box", "http://box:8380", "-c", str(config)])

    loaded = load_config(config)
    assert "demo" in loaded.tools.mcp_servers
    assert loaded.agents.defaults.model == "test"


def test_list_and_remove(tmp_path: Path) -> None:
    config = _agent_config(tmp_path)
    runner.invoke(app, ["client", "add", "http", "box", "http://box:8380", "-c", str(config)])
    runner.invoke(app, ["client", "add", "ssh", "connect", "lap", "--host", "lap", "--user", "u", "-c", str(config)])

    listed = runner.invoke(app, ["client", "list", "-c", str(config)])

    assert "box: http" in listed.output
    assert "lap: ssh/connect" in listed.output

    removed = runner.invoke(app, ["client", "remove", "box", "-c", str(config)])

    assert removed.exit_code == 0
    assert "box" not in _machines(config)


def test_list_is_empty_before_anything_is_added(tmp_path: Path) -> None:
    result = runner.invoke(app, ["client", "list", "-c", str(_agent_config(tmp_path))])

    assert "no machines configured" in result.output


def test_remove_rejects_unknown_machines(tmp_path: Path) -> None:
    result = runner.invoke(app, ["client", "remove", "ghost", "-c", str(_agent_config(tmp_path))])

    assert result.exit_code == 2
    assert "unknown machine" in result.output


def test_add_rejects_a_bad_url(tmp_path: Path) -> None:
    config = _agent_config(tmp_path)

    result = runner.invoke(app, ["client", "add", "http", "box", "box:8380", "-c", str(config)])

    assert result.exit_code != 0
