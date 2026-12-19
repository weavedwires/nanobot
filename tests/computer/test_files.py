from __future__ import annotations

import asyncio
import io
import json
from pathlib import Path

from mcp import types
from starlette.testclient import TestClient

from nanobot.computer.config import init_config, load_config
from nanobot.computer.files import FilesTunnel, FileStore, build_files_app
from nanobot.computer.server import _watch_ssh_stderr, build_server, dial_command
from nanobot.computer.tools import ComputerTools


def _client(tmp_path: Path, token: str = "secret") -> TestClient:
    return TestClient(build_files_app(FileStore(tmp_path), token))


def _auth(token: str = "secret") -> dict[str, str]:
    return {"Authorization": f"Bearer {token}"}


def test_file_store_resolves_relative_and_absolute(tmp_path: Path) -> None:
    store = FileStore(tmp_path)

    assert store.resolve("a/b.bin") == tmp_path.resolve() / "a" / "b.bin"
    assert store.resolve("/etc/hostname") == Path("/etc/hostname")


def test_gateway_streams_bytes_up_and_down(tmp_path: Path) -> None:
    client = _client(tmp_path)
    payload = bytes(range(256)) * 1024

    uploaded = client.post("/files/dir/raw.bin", content=payload, headers=_auth())
    downloaded = client.get("/files/dir/raw.bin", headers=_auth())

    assert uploaded.status_code == 200
    assert uploaded.json()["bytes"] == len(payload)
    assert (tmp_path / "dir" / "raw.bin").read_bytes() == payload
    assert downloaded.status_code == 200
    assert downloaded.content == payload


def test_gateway_reads_an_absolute_path(tmp_path: Path) -> None:
    client = _client(tmp_path)
    target = tmp_path / "abs.bin"
    target.write_bytes(b"absolute")

    response = client.get(f"/files/{target}", headers=_auth())

    assert response.status_code == 200
    assert response.content == b"absolute"


def test_gateway_requires_the_token(tmp_path: Path) -> None:
    client = _client(tmp_path)
    (tmp_path / "a.bin").write_bytes(b"x")

    assert client.get("/files/a.bin").status_code == 401
    assert client.post("/files/a.bin", content=b"y").status_code == 401
    assert client.get("/files/a.bin", headers=_auth("wrong")).status_code == 401


def test_gateway_reports_a_missing_file(tmp_path: Path) -> None:
    response = _client(tmp_path).get("/files/absent.bin", headers=_auth())

    assert response.status_code == 404


def test_files_info_is_only_on_dialing_servers(tmp_path: Path) -> None:
    plain = build_server(ComputerTools(tmp_path))
    listed = asyncio.run(plain.request_handlers[types.ListToolsRequest](types.ListToolsRequest(method="tools/list")))
    assert "files_info" not in {tool.name for tool in listed.root.tools}

    tunnel = FilesTunnel(token="tok", remote_port=4321)
    dialing = build_server(ComputerTools(tmp_path), files=tunnel)
    listed = asyncio.run(dialing.request_handlers[types.ListToolsRequest](types.ListToolsRequest(method="tools/list")))
    assert "files_info" in {tool.name for tool in listed.root.tools}
    request = types.CallToolRequest(
        method="tools/call", params=types.CallToolRequestParams(name="files_info", arguments={}),
    )
    answer = asyncio.run(dialing.request_handlers[types.CallToolRequest](request))
    assert json.loads(answer.root.content[0].text) == {"port": 4321, "token": "tok"}


def test_dial_command_forwards_the_file_gateway_port(tmp_path: Path) -> None:
    path, _ = init_config(tmp_path / "computer.json", workspace=str(tmp_path))
    payload = json.loads(path.read_text(encoding="utf-8"))
    payload["connection"]["type"] = "ssh"
    payload["connection"]["ssh"] = {"mode": "connect", "host": "bot", "user": "u"}
    path.write_text(json.dumps(payload), encoding="utf-8")
    config = load_config(path)

    plain = dial_command(config)
    forwarded = dial_command(config, forward_port=5555)

    assert "-R" not in plain
    assert forwarded[forwarded.index("-R") + 1] == "127.0.0.1:0:127.0.0.1:5555"
    assert "ExitOnForwardFailure=yes" in forwarded


def test_ssh_stderr_reveals_the_allocated_port() -> None:
    tunnel = FilesTunnel(token="tok")
    stream = io.BytesIO(
        b"Allocated port 45678 for remote forward to 127.0.0.1:5555\n"
    )

    _watch_ssh_stderr(stream, tunnel)

    assert tunnel.remote_port == 45678
