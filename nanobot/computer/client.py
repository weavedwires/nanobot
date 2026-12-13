"""Bot side of a `nanobot computer`: transport, reachability, tool calls."""

from __future__ import annotations

import asyncio
import contextlib
import shutil
from dataclasses import dataclass, field
from functools import partial
from typing import Any, cast

from mcp import ClientSession, types

from nanobot.config.schema import ComputerConnectionConfig, ComputerTargetConfig


class ComputerUnreachableError(RuntimeError):
    """Raised when a remote computer does not answer in time."""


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

            if conn.mode == "connect" and not (conn.command or self.ssh_command()):
                return f"{self.name}: connection.command must not be empty"
            return None
        return f"{self.name}: unknown connection.type {conn.type!r}"

    @property
    def base_url(self) -> str:
        return self.connection.url.rstrip("/")

    @property
    def headers(self) -> dict[str, str]:
        return {"Authorization": f"Bearer {self.token}"} if self.token else {}

    def ssh_command(self) -> list[str]:
        """``ssh host -- <computer command>``: MCP runs over the session's stdin/stdout."""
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
        target = f"{conn.user}@{conn.host}" if conn.user else conn.host
        command = conn.command or ["nanobot", "computer", "serve", "--stdio"]
        return [*parts, target, "--", *command]

    def attach_command(self) -> list[str]:
        """``attach``: the bridge socket appears to the MCP client as this process's stdio."""
        command = list(self.connection.command or [])
        if command:
            return command
        return ["nanobot", "computer", "attach"]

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
        if worker is None:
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
            with contextlib.suppress(Exception):
                await asyncio.wait_for(task, timeout=10)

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
            except Exception as exc:  # noqa: BLE001 - transport died; callers see it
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
            finally:
                if self._ready is not None and self._stopping:
                    return
