"""HTTP MCP surface of the standalone computer side.

Both MCP transports are served on one port: `/sse` for clients that speak SSE,
`/mcp` for streamable HTTP. Everything except the liveness probe requires the
bearer token from the computer side config.

The server is built on the low-level MCP `Server` on purpose: the tool schemas
must be the agent's own JSON Schemas, not ones inferred from a wrapper signature.
"""

from __future__ import annotations

import argparse
import secrets
import shutil
from collections.abc import AsyncIterator, Awaitable, Callable
from contextlib import asynccontextmanager
from typing import Any

from mcp import types
from mcp.server.lowlevel import Server
from mcp.server.sse import SseServerTransport
from mcp.server.streamable_http_manager import StreamableHTTPSessionManager
from starlette.applications import Starlette
from starlette.requests import Request
from starlette.responses import JSONResponse, Response
from starlette.routing import Route
from starlette.types import ASGIApp, Receive, Scope, Send

from nanobot.computer.config import ComputerConfig
from nanobot.computer.tools import ComputerTools

HEALTH_PATH = "/healthz"
SSE_PATH = "/sse"
MESSAGES_PATH = "/messages/"
STREAMABLE_PATH = "/mcp"


class _AsgiRoute:
    """Let Starlette treat an ASGI callable as a route without request/response."""

    def __init__(self, app: ASGIApp) -> None:
        self._app = app

    async def __call__(self, scope: Scope, receive: Receive, send: Send) -> None:
        await self._app(scope, receive, send)


class BearerAuth:
    """Reject any request without the configured bearer token."""

    def __init__(self, app: ASGIApp, token: str) -> None:
        self._app = app
        self._expected = f"Bearer {token}".encode("latin-1")

    async def __call__(self, scope: Scope, receive: Receive, send: Send) -> None:
        if scope["type"] == "http" and scope["path"] != HEALTH_PATH:
            headers = dict(scope.get("headers") or [])
            provided = headers.get(b"authorization", b"")
            if not secrets.compare_digest(provided, self._expected):
                await JSONResponse({"error": "unauthorized"}, status_code=401)(scope, receive, send)
                return
        await self._app(scope, receive, send)


def check_mcp_version() -> None:
    """The daemon speaks the 1.x MCP API; 2.x moved the low-level server surface."""
    from importlib.metadata import PackageNotFoundError, version

    try:
        installed = version("mcp")
    except PackageNotFoundError:  # pragma: no cover - mcp is a hard dependency
        return
    major = installed.split(".", 1)[0]
    if major.isdigit() and int(major) >= 2:
        raise RuntimeError(
            f"mcp {installed} is not supported: install mcp>=1.26,<2 "
            "(`uv pip install 'mcp>=1.26,<2'` or the pin from pyproject.toml)"
        )


def build_server(tools: ComputerTools) -> Server:
    check_mcp_version()
    server: Server = Server("nanobot-computer")

    @server.list_tools()
    async def list_tools() -> list[types.Tool]:
        return [
            types.Tool(
                name=tool.name,
                description=tool.description,
                inputSchema=dict(tool.parameters or {}),
            )
            for tool in tools.tools
        ]

    @server.call_tool()
    async def call_tool(name: str, arguments: dict[str, Any] | None) -> list[types.TextContent]:
        try:
            text = await tools.call(name, arguments or {})
        except Exception as exc:  # noqa: BLE001 - reported to the caller as tool output
            return [types.TextContent(type="text", text=f"{type(exc).__name__}: {exc}")]
        return [types.TextContent(type="text", text=text)]

    return server


async def _healthz(_: Request) -> Response:
    return JSONResponse({"ok": True})


def build_app(config: ComputerConfig) -> Starlette:
    tools = ComputerTools(config.workspace_path)
    server = build_server(tools)

    sse = SseServerTransport(MESSAGES_PATH)
    session_manager = StreamableHTTPSessionManager(app=server, stateless=True)

    async def sse_endpoint(scope: Scope, receive: Receive, send: Send) -> None:
        async with sse.connect_sse(scope, receive, send) as streams:
            await server.run(streams[0], streams[1], server.create_initialization_options())

    async def messages_endpoint(scope: Scope, receive: Receive, send: Send) -> None:
        await sse.handle_post_message(scope, receive, send)

    async def streamable_endpoint(scope: Scope, receive: Receive, send: Send) -> None:
        await session_manager.handle_request(scope, receive, send)

    @asynccontextmanager
    async def lifespan(_: Starlette) -> AsyncIterator[None]:
        async with session_manager.run():
            yield

    routes = [
        Route(HEALTH_PATH, _healthz),
        Route(SSE_PATH, _AsgiRoute(sse_endpoint), methods=["GET"]),
        Route(MESSAGES_PATH, _AsgiRoute(messages_endpoint), methods=["POST"]),
        Route(STREAMABLE_PATH, _AsgiRoute(streamable_endpoint), methods=["GET", "POST", "DELETE"]),
    ]
    return Starlette(routes=routes, lifespan=lifespan)


def serve_stdio(config: ComputerConfig) -> None:
    """Serve MCP over stdin/stdout: the transport used when the agent dials in with ssh."""
    import anyio
    from mcp.server.stdio import stdio_server

    tools = ComputerTools(config.workspace_path)
    server = build_server(tools)

    async def run() -> None:
        async with stdio_server() as (read_stream, write_stream):
            await server.run(
                read_stream, write_stream, server.create_initialization_options()
            )

    anyio.run(run)


def dial_command(config: ComputerConfig) -> list[str]:
    """``ssh bot -- <command>``: the computer opens the channel to the bot itself."""
    ssh = config.connection.ssh
    ssh_binary = shutil.which("ssh") or "ssh"
    parts = [
        ssh_binary,
        "-T",
        "-o", "BatchMode=yes",
        "-o", "ServerAliveInterval=15",
        "-o", "ServerAliveCountMax=3",
        "-o", "StrictHostKeyChecking=accept-new",
    ]
    if ssh.identity_file:
        parts += ["-i", ssh.identity_file]
    for option in ssh.options:
        parts += ["-o", option]
    if ssh.port:
        parts += ["-p", str(ssh.port)]
    target = f"{ssh.user}@{ssh.host}" if ssh.user else ssh.host
    return [*parts, target, "--", *ssh.command]


def serve_dialing_bot(config: ComputerConfig) -> None:
    """Computer-dials-bot mode: the stdio MCP server talks into the ssh channel."""
    import subprocess
    from io import TextIOWrapper

    import anyio
    from mcp.server.stdio import stdio_server

    tools = ComputerTools(config.workspace_path)
    command = dial_command(config)

    async def run() -> None:
        while True:
            server = build_server(tools)
            process = subprocess.Popen(
                command,
                stdin=subprocess.PIPE,
                stdout=subprocess.PIPE,
                stderr=None,
            )
            assert process.stdin is not None and process.stdout is not None
            inbound = anyio.wrap_file(
                TextIOWrapper(process.stdout, encoding="utf-8", errors="replace")
            )
            outbound = anyio.wrap_file(TextIOWrapper(process.stdin, encoding="utf-8"))
            try:
                async with stdio_server(stdin=inbound, stdout=outbound) as (read_stream, write_stream):
                    await server.run(read_stream, write_stream, server.create_initialization_options())
            except Exception as exc:  # noqa: BLE001 - the bot may go away at any time
                print(f"ssh channel ended: {type(exc).__name__}: {exc}", flush=True)
            finally:
                process.terminate()
                try:
                    process.wait(timeout=5)
                except subprocess.TimeoutExpired:
                    process.kill()
            await anyio.sleep(5)

    anyio.run(run)


def serve(config: ComputerConfig) -> None:
    import uvicorn

    conn = config.connection
    app = BearerAuth(build_app(config), config.token)
    tls_enabled = conn.type == "https" or conn.tls.enabled
    tls_kwargs: dict[str, Any] = {}
    if tls_enabled:
        tls_kwargs = {
            "ssl_certfile": str(conn.tls.certfile),
            "ssl_keyfile": str(conn.tls.keyfile),
        }
    scheme = "https" if tls_enabled else "http"
    print(f"nanobot computer listening on {scheme}://{conn.listen}:{conn.port}", flush=True)
    print(f"  transport: {conn.type}", flush=True)
    print(f"  work:      {config.workspace_path}", flush=True)
    print(f"  sse:       {scheme}://{conn.listen}:{conn.port}{SSE_PATH}", flush=True)
    print(f"  stream:    {scheme}://{conn.listen}:{conn.port}{STREAMABLE_PATH}", flush=True)
    uvicorn.run(app, host=conn.listen, port=conn.port, log_level="info", **tls_kwargs)


def main(argv: list[str] | None = None) -> int:
    from nanobot.computer.config import ComputerConfigError, load_config

    parser = argparse.ArgumentParser(prog="nanobot computer serve")
    parser.add_argument("--config", default=None, help="path to computer.json")
    parser.add_argument("--stdio", action="store_true", help="serve MCP over stdin/stdout instead of HTTP")
    args = parser.parse_args(argv)
    try:
        config = load_config(args.config)
    except ComputerConfigError as exc:
        print(f"error: {exc}")
        return 2
    if args.stdio:
        serve_stdio(config)
        return 0
    if config.connection.type == "ssh" and config.connection.ssh.mode == "connect":
        serve_dialing_bot(config)
        return 0
    serve(config)
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
