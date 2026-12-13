from __future__ import annotations

import os
import select
import subprocess
import sys
import time
from pathlib import Path

import pytest

pytestmark = pytest.mark.skipif(
    sys.platform == "win32", reason="the bridge uses unix sockets"
)


def _spawn(code: str, env: dict[str, str]) -> subprocess.Popen[bytes]:
    return subprocess.Popen(
        [sys.executable, "-c", code],
        stdin=subprocess.PIPE,
        stdout=subprocess.PIPE,
        stderr=subprocess.PIPE,
        env=env,
    )


def _readline(stream, timeout: float = 10.0) -> bytes | None:
    ready, _, _ = select.select([stream], [], [], timeout)
    return stream.readline() if ready else None


@pytest.fixture()
def socket_path(tmp_path: Path) -> Path:
    return tmp_path / "bridge.sock"


def _env() -> dict[str, str]:
    env = dict(os.environ)
    env["PYTHONPATH"] = str(Path(__file__).resolve().parents[2])
    return env


def test_bridge_moves_bytes_in_both_directions(socket_path: Path) -> None:
    env = _env()
    bridge = _spawn(
        f"from nanobot.computer.bridge import run_bridge; run_bridge({str(socket_path)!r})", env
    )
    try:
        for _ in range(100):
            if socket_path.exists():
                break
            time.sleep(0.05)
        assert socket_path.exists()

        import socket

        client = socket.socket(socket.AF_UNIX)
        client.settimeout(10)
        client.connect(str(socket_path))
        try:
            client.sendall(b"from-bot\n")
            assert _readline(bridge.stdout) == b"from-bot\n"

            bridge.stdin.write(b"from-channel\n")
            bridge.stdin.flush()
            assert client.recv(4096) == b"from-channel\n"
        finally:
            client.close()
    finally:
        bridge.terminate()
        bridge.wait(timeout=10)


def test_bridge_accepts_a_second_attachment(socket_path: Path) -> None:
    env = _env()
    bridge = _spawn(
        f"from nanobot.computer.bridge import run_bridge; run_bridge({str(socket_path)!r})", env
    )
    try:
        for _ in range(100):
            if socket_path.exists():
                break
            time.sleep(0.05)

        import socket

        for index in (1, 2):
            client = socket.socket(socket.AF_UNIX)
            client.settimeout(10)
            client.connect(str(socket_path))
            try:
                client.sendall(b"hi-%d\n" % index)
                assert _readline(bridge.stdout) == b"hi-%d\n" % index
                bridge.stdin.write(b"ack-%d\n" % index)
                bridge.stdin.flush()
                assert client.recv(4096) == b"ack-%d\n" % index
            finally:
                client.close()
    finally:
        bridge.terminate()
        bridge.wait(timeout=10)


def test_attach_forwards_between_stdin_and_the_socket(socket_path: Path) -> None:
    env = _env()
    bridge = _spawn(
        f"from nanobot.computer.bridge import run_bridge; run_bridge({str(socket_path)!r})", env
    )
    attach = None
    try:
        for _ in range(100):
            if socket_path.exists():
                break
            time.sleep(0.05)
        attach = _spawn(
            f"from nanobot.computer.bridge import run_attach; run_attach({str(socket_path)!r})", env
        )
        time.sleep(0.5)

        attach.stdin.write(b"bot-to-channel\n")
        attach.stdin.flush()
        assert _readline(bridge.stdout) == b"bot-to-channel\n"

        bridge.stdin.write(b"channel-to-bot\n")
        bridge.stdin.flush()
        assert _readline(attach.stdout) == b"channel-to-bot\n"
    finally:
        for process in (attach, bridge):
            if process is None:
                continue
            process.terminate()
            try:
                process.wait(timeout=10)
            except subprocess.TimeoutExpired:
                process.kill()
