"""`nanobot computer`: serve this machine's file and shell tools to the bot over MCP."""

from __future__ import annotations

import json
import socket
import sys
from pathlib import Path
from typing import NoReturn

import typer

from nanobot.computer.config import (
    CONFIG_FILENAME,
    DEFAULT_LISTEN,
    DEFAULT_PORT,
    ComputerConfigError,
    config_path,
    init_config,
    load_config,
)

app = typer.Typer(help="Serve this machine's file and shell tools to a nanobot agent.")


def _fail(message: str) -> NoReturn:
    typer.echo(f"error: {message}", err=True)
    raise typer.Exit(code=2)


def _agent_snippet(config, name: str) -> str:
    conn = config.connection
    scheme = "https" if conn.type == "https" or conn.tls.enabled else "http"
    host = "127.0.0.1" if conn.listen in {"0.0.0.0", "::"} else conn.listen
    payload = {
        "timeout": 10,
        "connection": {
            "type": "stdio" if conn.type == "stdio" else conn.type,
            "token": "" if conn.type == "stdio" else config.token,
            "url": "" if conn.type == "stdio" else f"{scheme}://{host}:{conn.port}",
        },
    }
    if conn.type == "stdio":
        payload["connection"]["mode"] = "connect"
    return json.dumps({"tools": {"computers": {name: payload}}}, indent=2)


@app.command("init")
def init(
    config: Path = typer.Option(None, "--config", help=f"path to {CONFIG_FILENAME}"),
    listen: str = typer.Option(DEFAULT_LISTEN, "--listen", help="address to bind"),
    port: int = typer.Option(DEFAULT_PORT, "--port", help="port to bind"),
    workspace: str = typer.Option(None, "--workspace", help="working directory for relative paths"),
    transport: str = typer.Option("http", "--type", help="http, https or stdio"),
    force: bool = typer.Option(False, "--force", help="overwrite the config and rotate the token"),
) -> None:
    """Create the computer side config with a fresh token."""
    try:
        path, config = init_config(
            config, listen=listen, port=port, workspace=workspace,
            connection_type=transport, force=force,
        )
    except ComputerConfigError as exc:
        _fail(str(exc))
    typer.echo(f"wrote {path}")
    typer.echo(f"work: {config.workspace_path}")
    typer.echo("")
    typer.echo("Paste this under tools in the agent config.json and rename the key:")
    typer.echo(_agent_snippet(config, socket.gethostname().split(".")[0] or "computer"))


@app.command("serve")
def serve(
    config: Path = typer.Option(None, "--config", help=f"path to {CONFIG_FILENAME}"),
) -> None:
    """Run the computer side in the foreground."""
    from nanobot.computer.server import serve as serve_config

    try:
        loaded = load_config(config)
    except ComputerConfigError as exc:
        _fail(str(exc))
    serve_config(loaded)


@app.command("setup")
def setup(
    config: Path = typer.Option(None, "--config", help=f"path to {CONFIG_FILENAME}"),
    name: str = typer.Option("nanobot-computer", "--name", help="systemd user unit name"),
    no_start: bool = typer.Option(False, "--no-start", help="install without starting"),
    dry_run: bool = typer.Option(False, "--dry-run", help="print the unit instead of installing it"),
) -> None:
    """Install and start the computer side as a systemd user service."""
    import sys as _sys

    from nanobot.computer.service import (
        ServiceError,
        force_command_hint,
        install,
        render_unit,
        unit_path,
    )

    try:
        loaded = load_config(config)
        if dry_run:
            typer.echo(f"# {unit_path(name)}")
            typer.echo(render_unit(config_path=config_path(config), python=_sys.executable, name=name))
            return
        target = install(config_path=config_path(config), name=name, start_now=not no_start)
    except (ComputerConfigError, ServiceError) as exc:
        _fail(str(exc))
    typer.echo(f"installed {target}")
    ssh = loaded.connection.ssh
    if loaded.connection.type == "ssh" and ssh.mode == "listen":
        typer.echo("")
        typer.echo("This computer is the ssh listen side; allow the bot to run only the server:")
        typer.echo(force_command_hint(config_path(config), sys.executable))
    typer.echo(f"listening: {loaded.listen}:{loaded.port} (workspace {loaded.workspace_path})")


@app.command("uninstall")
def uninstall(
    name: str = typer.Option("nanobot-computer", "--name", help="systemd user unit name"),
) -> None:
    """Stop and remove the systemd user service."""
    from nanobot.computer.service import ServiceError, uninstall as remove

    try:
        target = remove(name=name)
    except ServiceError as exc:
        _fail(str(exc))
    typer.echo(f"removed {target}")


@app.command("control")
def control(
    action: str = typer.Argument(..., help="start, stop, restart or status"),
    name: str = typer.Option("nanobot-computer", "--name", help="systemd user unit name"),
) -> None:
    """Start, stop, restart or inspect the service."""
    from nanobot.computer.service import ServiceError, control as run_control

    try:
        typer.echo(run_control(action, name=name))
    except ServiceError as exc:
        _fail(str(exc))


@app.command("bridge")
def bridge(
    socket: str = typer.Option(..., "--socket", help="unix socket to expose the incoming ssh channel on"),
) -> None:
    """Listen side of an ssh channel: sshd runs this, the bot attaches to the socket."""
    from nanobot.computer.bridge import run_bridge

    run_bridge(socket)


@app.command("attach")
def attach(
    socket: str = typer.Option(..., "--socket", help="unix socket the bridge published"),
) -> None:
    """Bot side: present the bridged channel to the MCP client as stdio."""
    from nanobot.computer.bridge import run_attach

    run_attach(socket)


@app.command("show")
def show(
    config: Path = typer.Option(None, "--config", help=f"path to {CONFIG_FILENAME}"),
    secrets_out: bool = typer.Option(False, "--token", help="print the full token"),
) -> None:
    """Print the effective config and the agent-side snippet."""
    try:
        loaded = load_config(config)
    except ComputerConfigError as exc:
        _fail(str(exc))
    conn = loaded.connection
    typer.echo(f"config: {config_path(config)}")
    typer.echo(f"work:   {loaded.workspace_path}")
    typer.echo(f"type:   {conn.type}")
    typer.echo(f"listen: {conn.listen}:{conn.port}")
    if conn.type == "https" or conn.tls.enabled:
        typer.echo(f"tls:    {conn.tls.certfile}")
    if conn.type == "stdio":
        typer.echo("stdio:  agent runs ssh and speaks MCP over the session")
    if secrets_out:
        typer.echo(f"token:  {loaded.token}")
    else:
        typer.echo(f"token:  {loaded.token[:6]}… (hidden, use --token to show it)")
