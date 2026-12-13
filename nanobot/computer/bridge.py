"""Bridge between an incoming ssh session and the bot's MCP client.

When the computer dials the bot, sshd on the bot starts ``bridge``: it takes the
channel it was given on stdin/stdout and exposes it on a local unix socket. The
bot's MCP client then starts ``attach``, whose stdin/stdout are the transport it
expects, and which forwards those bytes into the socket.

Only the listen side needs this; when the bot dials the computer, the MCP server
is started directly by ssh on the computer.

The ssh channel lives as long as the computer keeps it open, and attachments come
and go; bytes read from the channel wait in a queue until an attachment arrives.
"""

from __future__ import annotations

import asyncio
import contextlib
import io
import os
import sys
from pathlib import Path
from typing import cast

from nanobot.computer.socket_path import default_socket_path

CHUNK = 65536


async def _read_channel(queue: asyncio.Queue[bytes]) -> None:
    """Read the ssh channel until it closes."""
    loop = asyncio.get_running_loop()
    while True:
        chunk = await loop.run_in_executor(None, cast(io.BufferedReader, sys.stdin.buffer).read1, CHUNK)
        if not chunk:
            await queue.put(b"")
            return
        await queue.put(chunk)


async def _queue_to_socket(queue: asyncio.Queue[bytes], writer: asyncio.StreamWriter) -> None:
    while True:
        chunk = await queue.get()
        if not chunk:
            with contextlib.suppress(Exception):
                writer.write_eof()
            return
        writer.write(chunk)
        await writer.drain()


async def _socket_to_stdout(reader: asyncio.StreamReader) -> None:
    while True:
        chunk = await reader.read(CHUNK)
        if not chunk:
            return
        sys.stdout.buffer.write(chunk)
        sys.stdout.buffer.flush()


async def _serve_bridge(socket_path: Path) -> None:
    socket_path.parent.mkdir(parents=True, exist_ok=True)
    if socket_path.exists():
        socket_path.unlink()

    queue: asyncio.Queue[bytes] = asyncio.Queue()
    sessions: asyncio.Queue[tuple[asyncio.StreamReader, asyncio.StreamWriter]] = asyncio.Queue()

    async def handler(reader: asyncio.StreamReader, writer: asyncio.StreamWriter) -> None:
        await sessions.put((reader, writer))

    server = await asyncio.start_unix_server(handler, path=str(socket_path))
    os.chmod(socket_path, 0o600)
    channel = asyncio.create_task(_read_channel(queue))
    try:
        while True:
            waiting = asyncio.create_task(sessions.get())
            done, _ = await asyncio.wait([waiting, channel], return_when=asyncio.FIRST_COMPLETED)
            if channel in done:
                waiting.cancel()
                return
            reader, writer = waiting.result()
            session = [
                asyncio.create_task(_socket_to_stdout(reader)),
                asyncio.create_task(_queue_to_socket(queue, writer)),
            ]
            done, pending = await asyncio.wait(session, return_when=asyncio.FIRST_COMPLETED)
            for task in pending:
                task.cancel()
            for task in done:
                with contextlib.suppress(Exception):
                    task.result()
            with contextlib.suppress(Exception):
                writer.close()
                await writer.wait_closed()
    finally:
        channel.cancel()
        server.close()
        with contextlib.suppress(Exception):
            await server.wait_closed()
        with contextlib.suppress(FileNotFoundError):
            socket_path.unlink()


async def _attach(socket_path: Path) -> None:
    reader, writer = await asyncio.open_unix_connection(str(socket_path))
    tasks = [
        asyncio.create_task(_stdin_to(writer)),
        asyncio.create_task(_socket_to_stdout(reader)),
    ]
    done, pending = await asyncio.wait(tasks, return_when=asyncio.FIRST_COMPLETED)
    for task in pending:
        task.cancel()
    for task in done:
        with contextlib.suppress(Exception):
            task.result()
    with contextlib.suppress(Exception):
        writer.close()
        await writer.wait_closed()


async def _stdin_to(writer: asyncio.StreamWriter) -> None:
    loop = asyncio.get_running_loop()
    while True:
        chunk = await loop.run_in_executor(None, cast(io.BufferedReader, sys.stdin.buffer).read1, CHUNK)
        if not chunk:
            with contextlib.suppress(Exception):
                writer.write_eof()
            return
        writer.write(chunk)
        await writer.drain()


def _require_unix_sockets() -> None:
    if not hasattr(asyncio, "start_unix_server"):
        raise RuntimeError(
            "the ssh bridge needs unix sockets, which this platform does not have: "
            "use the http or https transport here instead"
        )


def run_bridge(socket_path: str | Path | None = None) -> None:
    """Listen side: expose this ssh session's bytes on the bridge socket."""
    _require_unix_sockets()
    asyncio.run(_serve_bridge(Path(socket_path).expanduser() if socket_path else default_socket_path()))


def run_attach(socket_path: str | Path | None = None) -> None:
    """Bot side: turn the bridge socket into the stdio transport of the MCP client."""
    _require_unix_sockets()
    asyncio.run(_attach(Path(socket_path).expanduser() if socket_path else default_socket_path()))
