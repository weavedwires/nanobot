from __future__ import annotations

import asyncio
import os
from pathlib import Path

import pytest

from nanobot.computer.client import ComputerUnreachableError, RemoteComputer
from nanobot.computer.files import FileStore
from nanobot.computer.server import _start_files_server
from nanobot.config.schema import ComputerConnectionConfig


def _http_target(port: int, token: str = "secret") -> RemoteComputer:
    return RemoteComputer(
        name="box",
        token=token,
        timeout=10,
        connection=ComputerConnectionConfig(type="http", url=f"http://127.0.0.1:{port}", token=token),
    )


def test_http_put_and_get_roundtrip(tmp_path: Path) -> None:
    port = _start_files_server(FileStore(tmp_path), "secret")
    target = _http_target(port)
    source = tmp_path / "local.bin"
    payload = bytes(range(256)) * 4096
    source.write_bytes(payload)

    sent = asyncio.run(target.put_file(source, "incoming/data.bin"))
    back = tmp_path / "back.bin"
    received = asyncio.run(target.get_file("incoming/data.bin", back))

    assert sent == received == len(payload)
    assert (tmp_path / "incoming" / "data.bin").read_bytes() == payload
    assert back.read_bytes() == payload


def test_http_get_by_absolute_path(tmp_path: Path) -> None:
    port = _start_files_server(FileStore(tmp_path), "secret")
    target = _http_target(port)
    absolute = tmp_path / "abs.bin"
    absolute.write_bytes(b"absolute")
    out = tmp_path / "out.bin"

    asyncio.run(target.get_file(str(absolute), out))

    assert out.read_bytes() == b"absolute"


def test_http_get_reports_a_missing_file(tmp_path: Path) -> None:
    port = _start_files_server(FileStore(tmp_path), "secret")
    target = _http_target(port)

    with pytest.raises(ComputerUnreachableError, match="404"):
        asyncio.run(target.get_file("absent.bin", tmp_path / "out.bin"))


def _fake_scp(bin_dir: Path) -> Path:
    """An ``scp`` that copies between local paths and a fake remote root."""
    bin_dir.mkdir(parents=True, exist_ok=True)
    script = bin_dir / "scp"
    script.write_text(
        "#!/usr/bin/env python3\n"
        "import os, pathlib, shutil, sys\n"
        "args = sys.argv[1:]\n"
        "remote = 'u@box:'\n"
        "def resolve(spec):\n"
        "    if spec.startswith(remote):\n"
        "        return pathlib.Path(os.environ['FAKE_SCP_ROOT']) / spec[len(remote):]\n"
        "    return pathlib.Path(spec)\n"
        "src, dst = resolve(args[-2]), resolve(args[-1])\n"
        "dst.parent.mkdir(parents=True, exist_ok=True)\n"
        "shutil.copyfile(src, dst)\n",
        encoding="utf-8",
    )
    script.chmod(0o755)
    return script


def _ssh_target() -> RemoteComputer:
    return RemoteComputer(
        name="box",
        timeout=10,
        connection=ComputerConnectionConfig(type="ssh", mode="connect", host="box", user="u"),
    )


def test_ssh_connect_put_and_get_go_through_scp(tmp_path: Path, monkeypatch) -> None:
    _fake_scp(tmp_path / "bin")
    root = tmp_path / "remote"
    monkeypatch.setenv("PATH", f"{tmp_path / 'bin'}:{os.environ['PATH']}")
    monkeypatch.setenv("FAKE_SCP_ROOT", str(root))
    target = _ssh_target()
    source = tmp_path / "local.bin"
    source.write_bytes(b"payload")

    asyncio.run(target.put_file(source, "drop/local.bin"))
    back = tmp_path / "back.bin"
    asyncio.run(target.get_file("drop/local.bin", back))

    assert (root / "drop" / "local.bin").read_bytes() == b"payload"
    assert back.read_bytes() == b"payload"


def _fake_ssh_with_tunnel(bin_dir: Path, python: str) -> Path:
    """Fake ssh: forced-command exec normally, a local-to-local -N -L proxy for tunnels."""
    bin_dir.mkdir(parents=True, exist_ok=True)
    script = bin_dir / "ssh"
    script.write_text(
        f"#!{python}\n"
        "import os, socket, sys, threading\n"
        "args = sys.argv[1:]\n"
        "if '-N' in args:\n"
        "    parts = args[args.index('-L') + 1].split(':')\n"
        "    local_host, local_port, remote_host, remote_port = parts[0], int(parts[1]), parts[2], int(parts[3])\n"
        "    server = socket.socket()\n"
        "    server.setsockopt(socket.SOL_SOCKET, socket.SO_REUSEADDR, 1)\n"
        "    server.bind((local_host, local_port))\n"
        "    server.listen(16)\n"
        "    def pump(a, b):\n"
        "        try:\n"
        "            while True:\n"
        "                data = a.recv(65536)\n"
        "                if not data: break\n"
        "                b.sendall(data)\n"
        "        except OSError:\n"
        "            pass\n"
        "        finally:\n"
        "            for s in (a, b):\n"
        "                try: s.shutdown(socket.SHUT_RDWR)\n"
        "                except OSError: pass\n"
        "    while True:\n"
        "        conn, _ = server.accept()\n"
        "        up = socket.create_connection((remote_host, remote_port))\n"
        "        threading.Thread(target=pump, args=(conn, up), daemon=True).start()\n"
        "        threading.Thread(target=pump, args=(up, conn), daemon=True).start()\n"
        "else:\n"
        "    os.execvp('sh', ['sh', '-c', os.environ['FAKE_SSH_COMMAND']])\n",
        encoding="utf-8",
    )
    script.chmod(0o755)
    return script


def test_ssh_daemon_put_and_get_flow_through_the_file_gateway(
    tmp_path: Path, monkeypatch
) -> None:
    import json
    import shlex
    import sys

    from nanobot.computer.config import init_config

    bin_dir = tmp_path / "bin"
    _fake_ssh_with_tunnel(bin_dir, sys.executable)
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
    source = tmp_path / "upload.bin"
    source.write_bytes(b"tunnel-bytes" * 2000)

    async def scenario() -> int:
        try:
            sent = await target.put_file(source, "sub/up.bin")
            back = tmp_path / "back.bin"
            received = await target.get_file("sub/up.bin", back)
            return sent if sent == received else -1
        finally:
            await target.close()

    assert asyncio.run(scenario()) == source.stat().st_size
    assert (work / "sub" / "up.bin").read_bytes() == source.read_bytes()
    assert (tmp_path / "back.bin").read_bytes() == source.read_bytes()


def test_scp_command_carries_the_connection_settings() -> None:
    target = RemoteComputer(
        name="box",
        timeout=10,
        connection=ComputerConnectionConfig(
            type="ssh", mode="connect", host="box", user="u", port=2222,
            identity_file="/keys/box",
        ),
    )

    command = target._scp_command()  # noqa: SLF001
    legacy = target._scp_command(legacy=True)  # noqa: SLF001

    assert command[command.index("-i") + 1] == "/keys/box"
    assert command[command.index("-P") + 1] == "2222"
    assert "-O" not in command
    assert "-O" in legacy
