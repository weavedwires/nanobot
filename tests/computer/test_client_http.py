from __future__ import annotations

import asyncio
import socket
import threading
import time
from pathlib import Path

import pytest

from nanobot.computer.client import ComputerUnreachable, RemoteComputer
from nanobot.computer.config import ComputerConfig, ConnectionConfig
from nanobot.computer.server import BearerAuth, build_app
from nanobot.config.schema import ComputerConnectionConfig


def _free_port() -> int:
    with socket.socket() as probe:
        probe.bind(("127.0.0.1", 0))
        return int(probe.getsockname()[1])


@pytest.fixture(scope="module")
def live_computer(tmp_path_factory):
    import uvicorn

    root = tmp_path_factory.mktemp("computer-http")
    port = _free_port()
    config = ComputerConfig(
        token="secret",
        workspace=str(root),
        connection=ConnectionConfig(type="http", listen="127.0.0.1", port=port),
    )
    app = BearerAuth(build_app(config), config.token)
    server = uvicorn.Server(uvicorn.Config(app, host="127.0.0.1", port=port, log_level="error"))
    thread = threading.Thread(target=server.run, daemon=True)
    thread.start()
    for _ in range(100):
        try:
            with socket.create_connection(("127.0.0.1", port), timeout=0.2):
                break
        except OSError:
            time.sleep(0.05)
    yield port, root
    server.should_exit = True
    thread.join(timeout=10)


def _target(port: int, token: str = "secret") -> RemoteComputer:
    return RemoteComputer(
        name="box",
        token=token,
        timeout=10,
        connection=ComputerConnectionConfig(
            type="http", url=f"http://127.0.0.1:{port}", token=token
        ),
    )


def test_http_check_and_call_over_a_real_daemon(live_computer) -> None:
    port, root = live_computer
    target = _target(port)

    asyncio.run(target.check())
    output = asyncio.run(target.call("exec", {"command": "pwd"}))
    assert str(root.resolve()) in output


def test_http_call_requires_the_token(live_computer) -> None:
    port, _ = live_computer
    target = _target(port, token="wrong")

    with pytest.raises(ComputerUnreachable):
        asyncio.run(target.call("exec", {"command": "pwd"}))


def test_http_check_reports_a_closed_port() -> None:
    target = _target(_free_port(), token="secret")

    with pytest.raises(ComputerUnreachable, match="unreachable"):
        asyncio.run(target.check())


def test_missing_url_is_reported_before_any_request() -> None:
    target = RemoteComputer(
        name="box", connection=ComputerConnectionConfig(type="http", url=""),
    )

    with pytest.raises(ComputerUnreachable, match="url is required"):
        asyncio.run(target.check())
