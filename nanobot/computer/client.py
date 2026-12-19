"""Bot side of a `nanobot computer`: transport, reachability, tool calls."""

from __future__ import annotations

import asyncio
import contextlib
import json
import shutil
import socket
from collections.abc import AsyncIterator
from dataclasses import dataclass, field
from functools import partial
from pathlib import Path
from typing import Any, cast
from urllib.parse import quote

from mcp import ClientSession, types

from nanobot.config.schema import ComputerConnectionConfig, ComputerTargetConfig

FILE_CHUNK = 1024 * 1024


class ComputerUnreachableError(RuntimeError):
    """Raised when a remote computer does not answer in time."""


def _quote_file_path(path: str) -> str:
    """Encode a file path for the gateway URL without letting dot segments collapse."""
    return "/".join(
        "%2E" * len(segment) if segment and set(segment) == {"."} else quote(segment, safe="")
        for segment in path.split("/")
    )


def _root_cause(exc: BaseException) -> str:
    """Unwrap the first real transport error out of task-group noise."""
    seen: set[int] = set()
    current: BaseException = exc
    while True:
        if id(current) in seen:
            return type(exc).__name__
        seen.add(id(current))
        nested: BaseException | None = None
        grouped = cast("tuple[BaseException, ...] | None", getattr(current, "exceptions", None))
        if grouped:
            nested = grouped[0]
        if nested is None:
            cause: BaseException | None = current.__cause__ or current.__context__
            if cause is not None and cause is not current:
                nested = cause
        if nested is None:
            text = str(current)
            return f"{type(current).__name__}: {text}" if text else type(current).__name__
        current = nested


def _flatten(result: types.CallToolResult) -> str:
    parts: list[str] = []
    for item in result.content:
        if isinstance(item, types.TextContent):
            parts.append(item.text)
        else:
            parts.append(f"[{item.type} content]")
    text = "\n".join(part for part in parts if part)
    return f"[remote error] {text}" if result.isError else text


async def _list_tools(session: ClientSession) -> types.ListToolsResult:
    return await session.list_tools()


async def _call_tool(
    session: ClientSession, tool: str, arguments: dict[str, Any]
) -> types.CallToolResult:
    return await session.call_tool(tool, arguments)


@dataclass
class RemoteComputer:
    """One configured computer, reachable over http, https or an ssh forward."""

    name: str
    token: str = ""
    workspace: str = ""
    timeout: float = 10.0
    notify_interval: float = 15.0
    connection: ComputerConnectionConfig = field(default_factory=ComputerConnectionConfig)
    _worker: Any = field(default=None, init=False, repr=False, compare=False)

    @classmethod
    def from_config(cls, name: str, config: ComputerTargetConfig) -> RemoteComputer:
        return cls(
            name=name,
            token=str(config.connection.token or "").strip(),
            workspace=str(config.workspace or ""),
            timeout=float(config.timeout or 10.0),
            notify_interval=float(config.notify_interval or 15.0),
            connection=config.connection,
        )

    def validate(self) -> str | None:
        """Return a human-readable problem, or None when the connection is usable."""
        conn = self.connection
        if conn.type == "http":
            if not conn.url.strip():
                return f"{self.name}: connection.url is required for http"
            if not conn.url.startswith(("http://", "https://")):
                return f"{self.name}: connection.url must start with http:// or https://"
            return None
        if conn.type == "https":
            if not conn.url.strip():
                return f"{self.name}: connection.url is required for https"
            if not conn.url.startswith("https://"):
                return f"{self.name}: connection.type is https but url is not https://"
            return None
        if conn.type == "ssh":
            if conn.mode is None:
                return f"{self.name}: connection.mode is required for ssh (listen or connect)"
            if conn.mode == "listen":
                return None
            if not conn.host.strip():
                return f"{self.name}: connection.host is required when the bot dials"
            return None
        return f"{self.name}: unknown connection.type {conn.type!r}"

    @property
    def base_url(self) -> str:
        return self.connection.url.rstrip("/")

    @property
    def direct_ssh(self) -> bool:
        """ssh connect without the daemon: every tool runs bot-side over plain ssh."""
        conn = self.connection
        return conn.type == "ssh" and conn.mode == "connect" and not conn.daemon

    @property
    def headers(self) -> dict[str, str]:
        return {"Authorization": f"Bearer {self.token}"} if self.token else {}

    def _ssh_options(self) -> list[str]:
        conn = self.connection
        ssh_binary = shutil.which("ssh") or "ssh"
        parts = [
            ssh_binary,
            "-T",
            "-o", "BatchMode=yes",
            "-o", "ServerAliveInterval=15",
            "-o", "ServerAliveCountMax=3",
            "-o", "StrictHostKeyChecking=accept-new",
        ]
        if conn.identity_file:
            parts += ["-i", conn.identity_file]
        for option in conn.options:
            parts += ["-o", option]
        if conn.port:
            parts += ["-p", str(conn.port)]
        return parts

    def ssh_command(self) -> list[str]:
        """``ssh host``: the peer's forced command serves MCP over stdin/stdout."""
        return [*self._ssh_options(), self._ssh_target()]

    def _ssh_target(self) -> str:
        conn = self.connection
        return f"{conn.user}@{conn.host}" if conn.user else conn.host

    def _scp_command(self, *, legacy: bool = False) -> list[str]:
        """``scp`` options over the same ssh login and key as the MCP channel."""
        conn = self.connection
        binary = shutil.which("scp") or "scp"
        parts = [
            binary,
            "-q",
            "-o", "BatchMode=yes",
            "-o", "ServerAliveInterval=15",
            "-o", "ServerAliveCountMax=3",
            "-o", "StrictHostKeyChecking=accept-new",
        ]
        if legacy:
            parts.append("-O")
        if conn.identity_file:
            parts += ["-i", conn.identity_file]
        for option in conn.options:
            parts += ["-o", option]
        if conn.port:
            parts += ["-P", str(conn.port)]
        return parts

    def attach_command(self) -> list[str]:
        """``attach``: this computer's bridge socket appears as the MCP client's stdio."""
        return ["nanobot", "computer", "host", "attach", "--identity", self.name]

    def _stdio_params(self) -> Any:
        from mcp import StdioServerParameters

        command = self.attach_command() if self.connection.mode == "listen" else self.ssh_command()
        return StdioServerParameters(
            command=command[0],
            args=command[1:],
            env=dict(self.connection.env) or None,
        )

    async def _stdio_call(self, action: Any, timeout: float) -> Any:
        """Run ``action`` inside one long-lived stdio session.

        The session must be opened, used and closed in a single task: the anyio
        streams under an MCP stdio transport cannot migrate between tasks.
        """
        worker = self._worker
        if worker is None or not worker.alive:
            worker = _StdioSession(self._stdio_params)
            self._worker = worker
            worker.start()
        return await asyncio.wait_for(worker.submit(action), timeout)

    async def close(self) -> None:
        worker, self._worker = self._worker, None
        if worker is not None:
            await worker.stop()

    async def check(self) -> None:
        """Raise ComputerUnreachableError unless the computer side answers."""
        problem = self.validate()
        if problem:
            raise ComputerUnreachableError(problem)
        if self.connection.type == "ssh":
            try:
                if self.direct_ssh:
                    from nanobot.computer.ssh_backend import SshBackend

                    await SshBackend(self.name, self.connection).check()
                else:
                    await self._stdio_call(_list_tools, self.timeout)
                return
            except Exception as exc:  # noqa: BLE001 - any failure means "not reachable"
                raise ComputerUnreachableError(f"{self.name}: {_root_cause(exc)}") from exc
        import httpx

        try:
            async with httpx.AsyncClient(timeout=self.timeout) as client:
                response = await client.get(f"{self.base_url}/healthz")
                response.raise_for_status()
        except Exception as exc:  # noqa: BLE001 - any transport failure means "not reachable"
            raise ComputerUnreachableError(f"{self.name}: unreachable ({_root_cause(exc)})") from exc

    async def call(self, tool: str, arguments: dict[str, Any]) -> str:
        problem = self.validate()
        if problem:
            raise ComputerUnreachableError(problem)
        try:
            if self.connection.type == "ssh":
                if self.direct_ssh:
                    from nanobot.computer.ssh_backend import SshBackend

                    return await SshBackend(self.name, self.connection).call(tool, dict(arguments))
                result = await self._stdio_call(
                    partial(_call_tool, tool=tool, arguments=dict(arguments)),
                    max(self.timeout, 60.0),
                )
                return _flatten(result)
            import httpx
            from mcp import ClientSession
            from mcp.client.streamable_http import streamable_http_client

            async with httpx.AsyncClient(headers=self.headers, timeout=self.timeout) as http_client:
                async with streamable_http_client(
                    f"{self.base_url}/mcp", http_client=http_client
                ) as (read_stream, write_stream, _):
                    async with ClientSession(read_stream, write_stream) as session:
                        await session.initialize()
                        result = await session.call_tool(tool, dict(arguments))
                        return _flatten(result)
        except Exception as exc:  # noqa: BLE001 - reported to the caller as a tool result
            raise ComputerUnreachableError(f"{self.name}: {_root_cause(exc)}") from exc

    async def put_file(self, source: Path, destination: str) -> int:
        """Upload a local file to the computer's file gateway; returns bytes sent."""
        problem = self.validate()
        if problem:
            raise ComputerUnreachableError(problem)
        sftp = (
            self.connection.type == "ssh"
            and self.connection.mode == "connect"
            and not self.connection.daemon
        )
        try:
            if sftp:
                await self._scp([str(source), f"{self._ssh_target()}:{destination}"])
                return source.stat().st_size
            return await self._put_stream(source, destination)
        except ComputerUnreachableError:
            raise
        except Exception as exc:  # noqa: BLE001 - reported to the caller
            raise ComputerUnreachableError(f"{self.name}: {_root_cause(exc)}") from exc

    async def get_file(self, source: str, destination: Path) -> int:
        """Download a file from the computer's file gateway; returns bytes written."""
        problem = self.validate()
        if problem:
            raise ComputerUnreachableError(problem)
        sftp = (
            self.connection.type == "ssh"
            and self.connection.mode == "connect"
            and not self.connection.daemon
        )
        destination.parent.mkdir(parents=True, exist_ok=True)
        try:
            if sftp:
                await self._scp([f"{self._ssh_target()}:{source}", str(destination)])
                return destination.stat().st_size
            return await self._get_stream(source, destination)
        except ComputerUnreachableError:
            raise
        except Exception as exc:  # noqa: BLE001 - reported to the caller
            raise ComputerUnreachableError(f"{self.name}: {_root_cause(exc)}") from exc

    async def _scp(self, operands: list[str]) -> None:
        async def attempt(legacy: bool) -> tuple[int, str]:
            process = await asyncio.create_subprocess_exec(
                *self._scp_command(legacy=legacy),
                *operands,
                stdout=asyncio.subprocess.DEVNULL,
                stderr=asyncio.subprocess.PIPE,
            )
            _, stderr = await process.communicate()
            return int(process.returncode or 0), stderr.decode("utf-8", "replace")

        code, error = await attempt(False)
        if code != 0 and ("sftp" in error.lower() or "subsystem" in error.lower()):
            code, error = await attempt(True)
        if code != 0:
            raise ComputerUnreachableError(f"{self.name}: scp failed ({error.strip()[:300]})")

    @contextlib.asynccontextmanager
    async def _file_gateway(self) -> AsyncIterator[tuple[str, dict[str, str]]]:
        """(files URL prefix, auth headers) where this computer's files answer the bot."""
        if self.connection.type in {"http", "https"}:
            yield f"{self.base_url}/files", self.headers
            return
        result = await self._stdio_call(
            partial(_call_tool, tool="files_info", arguments={}),
            max(self.timeout, 10.0),
        )
        text = _flatten(result)
        try:
            payload = json.loads(text)
            port = int(payload.get("port") or 0)
            token = str(payload.get("token") or "")
        except (ValueError, TypeError, AttributeError) as exc:
            raise ComputerUnreachableError(f"{self.name}: bad files_info answer: {text[:100]}") from exc
        if port <= 0 or not token:
            raise ComputerUnreachableError(f"{self.name}: file gateway tunnel is not ready")
        headers = {"Authorization": f"Bearer {token}"}
        if self.connection.mode == "listen":
            yield f"http://127.0.0.1:{port}/files", headers
            return
        async with self._local_tunnel(port) as local_port:
            yield f"http://127.0.0.1:{local_port}/files", headers

    @contextlib.asynccontextmanager
    async def _local_tunnel(self, remote_port: int) -> AsyncIterator[int]:
        """``ssh -N -L`` to the computer's loopback file gateway; yields the bot-side port."""
        last_error = ""
        for _ in range(3):
            local_port = _free_port()
            argv = [
                *self._ssh_options(),
                "-N",
                "-L", f"127.0.0.1:{local_port}:127.0.0.1:{remote_port}",
                self._ssh_target(),
            ]
            process = await asyncio.create_subprocess_exec(
                *argv,
                stdin=asyncio.subprocess.DEVNULL,
                stdout=asyncio.subprocess.DEVNULL,
                stderr=asyncio.subprocess.PIPE,
            )
            if await _wait_port(process, local_port):
                try:
                    yield local_port
                finally:
                    with contextlib.suppress(ProcessLookupError):
                        process.terminate()
                    with contextlib.suppress(Exception):
                        await asyncio.wait_for(process.wait(), 5)
                return
            stderr = b""
            if process.stderr is not None:
                with contextlib.suppress(Exception):
                    stderr = await asyncio.wait_for(process.stderr.read(), 2)
            with contextlib.suppress(ProcessLookupError):
                process.kill()
            last_error = _decode(stderr).strip()
        raise ComputerUnreachableError(f"{self.name}: ssh file tunnel failed: {last_error[:200]}")

    async def _put_stream(self, source: Path, destination: str) -> int:
        import httpx

        size = 0

        async def chunks() -> AsyncIterator[bytes]:
            nonlocal size
            with source.open("rb") as handle:
                while chunk := handle.read(FILE_CHUNK):
                    size += len(chunk)
                    yield chunk

        async with self._file_gateway() as (base, headers):
            url = f"{base}/{_quote_file_path(destination)}"
            async with httpx.AsyncClient(headers=headers, timeout=httpx.Timeout(None)) as client:
                response = await client.post(url, content=chunks())
                await _check_gateway(response)
        return size

    async def _get_stream(self, source: str, destination: Path) -> int:
        import httpx

        size = 0
        async with self._file_gateway() as (base, headers):
            url = f"{base}/{_quote_file_path(source)}"
            async with httpx.AsyncClient(headers=headers, timeout=httpx.Timeout(None)) as client:
                async with client.stream("GET", url) as response:
                    await _check_gateway(response)
                    with destination.open("wb") as handle:
                        async for chunk in response.aiter_bytes(FILE_CHUNK):
                            handle.write(chunk)
                            size += len(chunk)
        return size


def _free_port() -> int:
    with socket.socket(socket.AF_INET, socket.SOCK_STREAM) as sock:
        sock.bind(("127.0.0.1", 0))
        return int(sock.getsockname()[1])


async def _wait_port(process: Any, port: int) -> bool:
    for _ in range(100):
        if process.returncode is not None:
            return False
        try:
            _reader, writer = await asyncio.open_connection("127.0.0.1", port)
        except OSError:
            await asyncio.sleep(0.05)
            continue
        writer.close()
        with contextlib.suppress(Exception):
            await writer.wait_closed()
        return True
    return False


async def _check_gateway(response: Any) -> None:
    if response.status_code != 200:
        await response.aread()
        raise ComputerUnreachableError(
            f"file gateway answered {response.status_code}: {response.text[:200]}"
        )


class _StdioSession:
    """One owner task per remote computer: opens the transport once, serves calls."""

    def __init__(self, params_factory: Any) -> None:
        self._params_factory = params_factory
        self._requests: asyncio.Queue[Any] = asyncio.Queue()
        self._ready: asyncio.Event | None = None
        self._task: asyncio.Task[None] | None = None
        self._stopping = False

    def start(self) -> None:
        self._ready = asyncio.Event()
        self._task = asyncio.create_task(self._run(), name="computer-stdio-session")

    @property
    def alive(self) -> bool:
        return self._task is not None and not self._task.done()

    async def submit(self, action: Any) -> Any:
        assert self._ready is not None
        loop = asyncio.get_running_loop()
        future: asyncio.Future[Any] = loop.create_future()
        await self._requests.put((action, future))
        return await future

    async def stop(self) -> None:
        self._stopping = True
        await self._requests.put(None)
        task, self._task = self._task, None
        if task is not None:
            try:
                await asyncio.wait_for(task, timeout=10)
            except (asyncio.CancelledError, Exception):
                pass

    async def _run(self) -> None:
        from mcp import ClientSession
        from mcp.client.stdio import stdio_client

        while not self._stopping:
            try:
                async with stdio_client(self._params_factory()) as (read_stream, write_stream):
                    async with ClientSession(read_stream, write_stream) as session:
                        await session.initialize()
                        assert self._ready is not None
                        self._ready.set()
                        while not self._stopping:
                            item = await self._requests.get()
                            if item is None:
                                return
                            action, future = item
                            try:
                                result = await action(session)
                            except Exception as exc:  # noqa: BLE001 - surfaced to the caller
                                if not future.done():
                                    future.set_exception(exc)
                                break
                            if not future.done():
                                future.set_result(result)
            except asyncio.CancelledError:
                raise
            except BaseException as exc:  # noqa: BLE001 - transport died; callers see it
                if isinstance(exc, (KeyboardInterrupt, SystemExit)):
                    raise
                self._ready = asyncio.Event()
                pending: list[Any] = []
                while not self._requests.empty():
                    pending.append(self._requests.get_nowait())
                for item in pending:
                    if item is not None and not item[1].done():
                        item[1].set_exception(exc)
                if self._stopping:
                    return
                await asyncio.sleep(0.5)
                self._ready = asyncio.Event()
