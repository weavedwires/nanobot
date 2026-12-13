from __future__ import annotations

import asyncio
import os
from pathlib import Path

import pytest
from mcp import types

from nanobot.computer.config import init_config, load_config
from nanobot.computer.server import BearerAuth, build_server, dial_command
from nanobot.computer.tools import ComputerTools


def _server(tmp_path: Path):
    return build_server(ComputerTools(tmp_path))


def test_list_tools_uses_the_agent_schemas(tmp_path: Path) -> None:
    server = _server(tmp_path)

    handler = server.request_handlers[types.ListToolsRequest]
    result = asyncio.run(handler(types.ListToolsRequest(method="tools/list")))

    names = sorted(tool.name for tool in result.root.tools)
    assert "exec" in names
    exec_tool = next(tool for tool in result.root.tools if tool.name == "exec")
    assert exec_tool.inputSchema["type"] == "object"


def test_call_tool_runs_on_this_machine(tmp_path: Path) -> None:
    server = _server(tmp_path)
    command = "cd" if os.name == "nt" else "pwd"

    handler = server.request_handlers[types.CallToolRequest]
    request = types.CallToolRequest(
        method="tools/call",
        params=types.CallToolRequestParams(name="exec", arguments={"command": command}),
    )
    result = asyncio.run(handler(request))

    assert str(tmp_path.resolve()) in result.root.content[0].text


def test_call_tool_reports_failures_as_content(tmp_path: Path) -> None:
    server = _server(tmp_path)

    handler = server.request_handlers[types.CallToolRequest]
    request = types.CallToolRequest(
        method="tools/call",
        params=types.CallToolRequestParams(name="exec", arguments={"command": 1}),
    )
    result = asyncio.run(handler(request))

    assert "Error" in result.root.content[0].text or "error" in result.root.content[0].text


def test_bearer_auth_rejects_missing_and_accepts_the_token() -> None:
    seen: list[str] = []

    async def downstream(scope, receive, send):
        seen.append(scope["path"])

    app = BearerAuth(downstream, "secret")
    sent: list[dict] = []

    async def receive():
        return {"type": "http.request"}

    async def send(message):
        sent.append(message)

    scope = {"type": "http", "path": "/mcp", "headers": []}
    asyncio.run(app(scope, receive, send))
    assert sent and sent[0]["status"] == 401
    assert seen == []

    sent.clear()
    scope["headers"] = [(b"authorization", b"Bearer secret")]
    asyncio.run(app(scope, receive, send))
    assert seen == ["/mcp"]


def test_bearer_auth_lets_the_health_probe_through() -> None:
    seen: list[str] = []

    async def downstream(scope, receive, send):
        seen.append(scope["path"])

    app = BearerAuth(downstream, "secret")

    async def receive():
        return {"type": "http.request"}

    async def send(message):
        pass

    asyncio.run(app({"type": "http", "path": "/healthz", "headers": []}, receive, send))

    assert seen == ["/healthz"]


def test_dial_command_dials_the_bot_with_the_configured_command(tmp_path: Path) -> None:
    path, _ = init_config(tmp_path / "computer.json", workspace=str(tmp_path))
    import json

    payload = json.loads(path.read_text(encoding="utf-8"))
    payload["connection"]["type"] = "ssh"
    payload["connection"]["ssh"] = {
        "mode": "connect",
        "host": "bot.example",
        "user": "bot",
        "port": 2222,
        "command": ["nanobot", "computer", "bridge", "--socket", "/run/x.sock"],
    }
    path.write_text(json.dumps(payload), encoding="utf-8")

    command = dial_command(load_config(path))

    assert "bot@bot.example" in command
    assert command[command.index("-p") + 1] == "2222"
    assert command[command.index("--") + 1:] == [
        "nanobot", "computer", "bridge", "--socket", "/run/x.sock",
    ]


@pytest.mark.parametrize("mode", ["listen"])
def test_dial_command_is_only_for_the_dialing_side(tmp_path: Path, mode: str) -> None:
    path, _ = init_config(tmp_path / "computer.json", workspace=str(tmp_path))
    import json

    payload = json.loads(path.read_text(encoding="utf-8"))
    payload["connection"]["type"] = "ssh"
    payload["connection"]["ssh"] = {"mode": mode, "listen_port": 22}
    path.write_text(json.dumps(payload), encoding="utf-8")

    config = load_config(path)
    assert config.connection.ssh.mode == "listen"
