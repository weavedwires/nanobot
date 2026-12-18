"""`nanobot computer`: run this machine's tools over MCP, and manage the machines the bot knows."""

from __future__ import annotations

import json
import socket
import sys
from pathlib import Path
from typing import TYPE_CHECKING, Any, NoReturn

import typer

from nanobot.computer.config import (
    CONFIG_FILENAME,
    DEFAULT_LISTEN,
    DEFAULT_PORT,
    ComputerConfig,
    ComputerConfigError,
    ConnectionType,
    SshMode,
    config_path,
    init_config,
    load_config,
)

if TYPE_CHECKING:
    from nanobot.config.schema import Config as AgentConfig

app = typer.Typer(help="Serve this machine's file and shell tools to a nanobot agent.")
host_app = typer.Typer(help="This machine: its config, service and ssh roles.")
client_app = typer.Typer(help="The bot side: which machines it knows about.")
init_app = typer.Typer(help="Create the config for this machine.")
ssh_init_app = typer.Typer(help="ssh configs: the side that listens and the side that dials.")
add_app = typer.Typer(help="Register a machine in the agent config.")
ssh_add_app = typer.Typer(help="ssh machines, either dialed by the bot or dialing it.")


def _fail(message: str) -> NoReturn:
    typer.echo(f"error: {message}", err=True)
    raise typer.Exit(code=2)


def _agent_snippet(config: ComputerConfig, name: str) -> str:
    conn = config.connection
    scheme = "https" if conn.type == "https" or conn.tls.enabled else "http"
    host = "127.0.0.1" if conn.listen in {"0.0.0.0", "::"} else conn.listen
    connection: dict[str, Any] = {
        "type": conn.type,
        "token": "" if conn.type == "ssh" else config.token,
        "url": "" if conn.type == "ssh" else f"{scheme}://{host}:{conn.port}",
    }
    if conn.type == "ssh":
        connection["mode"] = "connect" if conn.ssh.mode == "listen" else "listen"
    payload: dict[str, Any] = {"timeout": 10, "connection": connection}
    return json.dumps({"tools": {"computers": {name: payload}}}, indent=2)


def _write(kind: ConnectionType, path: Path | None, listen: str, port: int,
           workspace: str | None, force: bool, ssh_mode: SshMode | None = None) -> None:
    try:
        target, config = init_config(
            path, listen=listen, port=port, workspace=workspace,
            connection_type=kind, force=force, ssh_mode=ssh_mode,
        )
    except ComputerConfigError as exc:
        _fail(str(exc))
    typer.echo(f"wrote {target}")
    typer.echo(f"work: {config.workspace_path}")
    typer.echo("")
    typer.echo("Register this machine on the bot:")
    typer.echo(_agent_snippet(config, socket.gethostname().split(".")[0] or "computer"))


def _write_ssh(mode: str, path: Path | None, workspace: str | None, host: str, user: str,
               port: int, force: bool) -> None:
    try:
        from nanobot.computer.config import ComputerConfig, ConnectionConfig, SshConfig, TlsConfig
        from nanobot.computer.service import bridge_command_hint, force_command_hint

        target = config_path(path)
        if target.exists() and not force:
            raise ComputerConfigError(
                f"config already exists: {target} (use --force to overwrite and rotate the token)"
            )
        ssh = SshConfig(
            mode=mode,  # type: ignore[arg-type]
            host=host,
            user=user,
            port=port,
        )
        config = ComputerConfig(
            token="",
            workspace=str(workspace or Path.home()),
            connection=ConnectionConfig(type="ssh", listen=DEFAULT_LISTEN, port=DEFAULT_PORT,
                                        tls=TlsConfig(), ssh=ssh),
        )
        config.validate()
        from nanobot.computer import config as config_module

        config_module.write_config(config, path, force=True)
    except ComputerConfigError as exc:
        _fail(str(exc))
    typer.echo(f"wrote {target}")
    typer.echo(f"work: {config.workspace_path}")
    if mode == "listen":
        typer.echo("")
        typer.echo("This machine is the ssh listen side; on the bot set mode = connect.")
        typer.echo("Allow the bot's key in ~/.ssh/authorized_keys:")
        typer.echo(force_command_hint(target, sys.executable))
    else:
        typer.echo("")
        typer.echo(f"dials {user}@{host}:{port}")
        typer.echo("Allow this machine's key in the bot's ~/.ssh/authorized_keys:")
        typer.echo(bridge_command_hint())


@init_app.command("http")
def init_http(
    port: int = typer.Argument(DEFAULT_PORT, help="port to listen on"),
    listen: str = typer.Option(DEFAULT_LISTEN, "--listen", help="address to bind"),
    workspace: str = typer.Option(None, "--workspace", help="working directory for relative paths"),
    config: Path = typer.Option(None, "--config", help=f"path to {CONFIG_FILENAME}"),
    force: bool = typer.Option(False, "--force", help="overwrite the config and rotate the token"),
) -> None:
    """Plain HTTP listener with a bearer token."""
    _write("http", config, listen, port, workspace, force)


@init_app.command("https")
def init_https(
    port: int = typer.Argument(DEFAULT_PORT, help="port to listen on"),
    listen: str = typer.Option(DEFAULT_LISTEN, "--listen", help="address to bind"),
    certfile: str = typer.Option(..., "--certfile", help="TLS certificate"),
    keyfile: str = typer.Option(..., "--keyfile", help="TLS private key"),
    workspace: str = typer.Option(None, "--workspace", help="working directory for relative paths"),
    config: Path = typer.Option(None, "--config", help=f"path to {CONFIG_FILENAME}"),
    force: bool = typer.Option(False, "--force", help="overwrite the config and rotate the token"),
) -> None:
    """HTTPS listener: the bot must reach it over TLS."""
    from nanobot.computer.config import init_config as _init

    try:
        target, cfg = _init(config, listen=listen, port=port, workspace=workspace,
                            connection_type="http", force=force)
    except ComputerConfigError as exc:
        _fail(str(exc))
    payload = json.loads(target.read_text(encoding="utf-8"))
    payload["connection"]["type"] = "https"
    payload["connection"]["tls"] = {"enabled": True, "certfile": certfile, "keyfile": keyfile}
    target.write_text(json.dumps(payload, indent=2) + "\n", encoding="utf-8")
    try:
        load_config(target)
    except ComputerConfigError as exc:
        target.unlink(missing_ok=True)
        _fail(str(exc))
    typer.echo(f"wrote {target}")
    typer.echo(f"work: {cfg.workspace_path}")
    typer.echo(f"tls:  {certfile}")


@ssh_init_app.command("listener")
def init_ssh_listener(
    workspace: str = typer.Option(None, "--workspace", help="working directory for relative paths"),
    ssh_port: int = typer.Option(22, "--ssh-port", help="port of this machine's sshd"),
    config: Path = typer.Option(None, "--config", help=f"path to {CONFIG_FILENAME}"),
    force: bool = typer.Option(False, "--force", help="overwrite the config"),
) -> None:
    """This machine keeps an sshd; the bot dials in and runs the MCP server here."""
    try:
        target, cfg = init_config(
            config, workspace=workspace, connection_type="ssh", force=force, ssh_mode="listen",
        )
    except ComputerConfigError as exc:
        _fail(str(exc))
    typer.echo(f"wrote {target}")
    typer.echo(f"work: {cfg.workspace_path}")
    typer.echo(f"sshd: port {ssh_port} (system sshd; the bot's key runs `nanobot computer serve --stdio`)")
    typer.echo("")
    typer.echo("On the bot:")
    typer.echo(_agent_snippet(cfg, socket.gethostname().split(".")[0] or "computer"))
    from nanobot.computer.service import force_command_hint

    typer.echo("")
    typer.echo("Allow the bot's key in ~/.ssh/authorized_keys:")
    typer.echo(force_command_hint(config_path(config), sys.executable))


@ssh_init_app.command("connect")
def init_ssh_connect(
    host: str = typer.Option(..., "--host", help="address of the bot"),
    user: str = typer.Option(..., "--user", help="ssh login on the bot"),
    ssh_port: int = typer.Option(22, "--ssh-port", help="ssh port on the bot"),
    workspace: str = typer.Option(None, "--workspace", help="working directory for relative paths"),
    config: Path = typer.Option(None, "--config", help=f"path to {CONFIG_FILENAME}"),
    force: bool = typer.Option(False, "--force", help="overwrite the config"),
) -> None:
    """This machine dials the bot over ssh and serves MCP over that channel."""
    _write_ssh("connect", config, workspace, host, user, ssh_port, force)


init_app.add_typer(ssh_init_app, name="ssh")
host_app.add_typer(init_app, name="init")
app.add_typer(host_app, name="host")


@host_app.command("serve")
def serve(
    config: Path = typer.Option(None, "--config", help=f"path to {CONFIG_FILENAME}"),
) -> None:
    """Run this machine's side in the foreground."""
    from nanobot.computer.server import serve as serve_config

    try:
        loaded = load_config(config)
    except ComputerConfigError as exc:
        _fail(str(exc))
    serve_config(loaded)


@host_app.command("setup")
def setup(
    config: Path = typer.Option(None, "--config", help=f"path to {CONFIG_FILENAME}"),
    name: str = typer.Option("nanobot-computer", "--name", help="systemd user unit name"),
    no_start: bool = typer.Option(False, "--no-start", help="install without starting"),
    dry_run: bool = typer.Option(False, "--dry-run", help="print the unit instead of installing it"),
) -> None:
    """Install and start this machine's side as a systemd user service."""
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
            typer.echo(render_unit(config_path=config_path(config), python=sys.executable, name=name))
            return
        target = install(config_path=config_path(config), name=name, start_now=not no_start)
    except (ComputerConfigError, ServiceError) as exc:
        _fail(str(exc))
    typer.echo(f"installed {target}")
    ssh = loaded.connection.ssh
    if loaded.connection.type == "ssh" and ssh.mode == "listen":
        typer.echo("")
        typer.echo("This machine is the ssh listen side; allow the bot's key in ~/.ssh/authorized_keys:")
        typer.echo(force_command_hint(config_path(config), sys.executable))


@host_app.command("uninstall")
def uninstall(
    name: str = typer.Option("nanobot-computer", "--name", help="systemd user unit name"),
) -> None:
    """Stop and remove the systemd user service."""
    from nanobot.computer.service import ServiceError
    from nanobot.computer.service import uninstall as remove

    try:
        target = remove(name=name)
    except ServiceError as exc:
        _fail(str(exc))
    typer.echo(f"removed {target}")


@host_app.command("control")
def control(
    action: str = typer.Argument(..., help="start, stop, restart or status"),
    name: str = typer.Option("nanobot-computer", "--name", help="systemd user unit name"),
) -> None:
    """Start, stop, restart or inspect the service."""
    from nanobot.computer.service import ServiceError
    from nanobot.computer.service import control as run_control

    try:
        typer.echo(run_control(action, name=name))
    except ServiceError as exc:
        _fail(str(exc))


@host_app.command("bridge")
def bridge(
    socket: str = typer.Option("", "--socket", help="override the derived bridge socket (debugging)"),
) -> None:
    """Listen side of an ssh channel: sshd runs this, the bot attaches to the socket."""
    from nanobot.computer.bridge import run_bridge

    run_bridge(socket or None)


@host_app.command("attach")
def attach(
    socket: str = typer.Option("", "--socket", help="override the derived bridge socket (debugging)"),
) -> None:
    """Bot side: present the bridged channel to the MCP client as stdio."""
    from nanobot.computer.bridge import run_attach

    run_attach(socket or None)


@host_app.command("show")
def show(
    config: Path = typer.Option(None, "--config", help=f"path to {CONFIG_FILENAME}"),
    secrets_out: bool = typer.Option(False, "--token", help="print the full token"),
) -> None:
    """Print this machine's config."""
    try:
        loaded = load_config(config)
    except ComputerConfigError as exc:
        _fail(str(exc))
    conn = loaded.connection
    typer.echo(f"config: {config_path(config)}")
    typer.echo(f"work:   {loaded.workspace_path}")
    typer.echo(f"type:   {conn.type}")
    if conn.type in {"http", "https"}:
        typer.echo(f"listen: {conn.listen}:{conn.port}")
    if conn.type == "https" or conn.tls.enabled:
        typer.echo(f"tls:    {conn.tls.certfile}")
    if conn.type == "ssh":
        if conn.ssh.mode == "connect":
            typer.echo(f"ssh:    dials {conn.ssh.user}@{conn.ssh.host}:{conn.ssh.port}")
        else:
            typer.echo(f"sshd:   port {conn.ssh.listen_port}")
    if secrets_out:
        typer.echo(f"token:  {loaded.token}")
    elif loaded.token:
        typer.echo(f"token:  {loaded.token[:6]}… (hidden, use --token to show it)")


def _agent_config_path(path: str | None) -> Path:
    from nanobot.config.loader import get_config_path

    return Path(path).expanduser() if path else get_config_path()


def _load_agent(path: str | None) -> AgentConfig:
    from nanobot.config.loader import load_config as load_agent_config

    return load_agent_config(_agent_config_path(path))


def _save_agent(config: AgentConfig, path: str | None) -> Path:
    from nanobot.config.loader import save_config as save_agent_config

    target = _agent_config_path(path)
    save_agent_config(config, target)
    return target


def _add(name: str, path: str | None, connection: dict[str, Any], timeout: float,
         notify_interval: float) -> None:
    from nanobot.config.schema import ComputerConnectionConfig, ComputerTargetConfig

    config = _load_agent(path)
    target = ComputerTargetConfig.model_validate(
        {
            "timeout": timeout,
            "notify_interval": notify_interval,
            "connection": connection,
        }
    )
    ComputerConnectionConfig.model_validate(connection)
    from nanobot.computer.client import RemoteComputer

    problem = RemoteComputer.from_config(name, target).validate()
    if problem:
        _fail(problem)
    config.tools.computers[name] = target
    written = _save_agent(config, path)
    typer.echo(f"{name}: {target.connection.type} "
               f"({'-> ' + target.connection.host if target.connection.host else target.connection.url})")
    typer.echo(f"config: {written}")


@add_app.command("http")
def add_http(
    name: str = typer.Argument(..., help="machine name used by change_computer"),
    url: str = typer.Argument(..., help="http(s)://host:port of the machine"),
    token: str = typer.Option("", "--token", help="bearer token printed by `nanobot computer init`"),
    timeout: float = typer.Option(10.0, "--timeout", help="seconds per call"),
    notify_interval: float = typer.Option(15.0, "--notify-interval", help="seconds between pings after a failure"),
    config: str = typer.Option(None, "--config", "-c", help="agent config path"),
) -> None:
    """Register a machine the bot reaches over http or https."""
    _add(name, config, {"type": "https" if url.startswith("https://") else "http",
                        "url": url, "token": token}, timeout, notify_interval)


@ssh_add_app.command("connect")
def add_ssh_connect(
    name: str = typer.Argument(..., help="machine name used by change_computer"),
    host: str = typer.Option(..., "--host", help="address of the machine"),
    user: str = typer.Option(..., "--user", help="ssh login on the machine"),
    ssh_port: int = typer.Option(22, "--ssh-port", help="ssh port on the machine"),
    timeout: float = typer.Option(10.0, "--timeout", help="seconds per call"),
    notify_interval: float = typer.Option(15.0, "--notify-interval", help="seconds between pings after a failure"),
    config: str = typer.Option(None, "--config", "-c", help="agent config path"),
) -> None:
    """Register a machine the bot dials over ssh."""
    _add(name, config, {"type": "ssh", "mode": "connect", "host": host, "user": user,
                        "port": ssh_port}, timeout, notify_interval)
    from nanobot.computer.service import authorized_key_hint

    typer.echo("Allow the bot's key in the computer's ~/.ssh/authorized_keys:")
    typer.echo(authorized_key_hint("nanobot computer serve --stdio"))


@ssh_add_app.command("listen")
def add_ssh_listen(
    name: str = typer.Argument(..., help="machine name used by change_computer"),
    timeout: float = typer.Option(10.0, "--timeout", help="seconds per call"),
    notify_interval: float = typer.Option(15.0, "--notify-interval", help="seconds between pings after a failure"),
    config: str = typer.Option(None, "--config", "-c", help="agent config path"),
) -> None:
    """Register a machine that dials the bot over ssh."""
    _add(name, config, {"type": "ssh", "mode": "listen"}, timeout, notify_interval)
    from nanobot.computer.service import bridge_command_hint

    typer.echo("Allow the computer's key in ~/.ssh/authorized_keys:")
    typer.echo(bridge_command_hint())


add_app.add_typer(ssh_add_app, name="ssh")
client_app.add_typer(add_app, name="add")
app.add_typer(client_app, name="client")


@client_app.command("list")
def list_machines(
    config: str = typer.Option(None, "--config", "-c", help="agent config path"),
) -> None:
    """List the machines registered in the agent config."""
    loaded = _load_agent(config)
    machines = loaded.tools.computers
    if not machines:
        typer.echo("no machines configured (add one with `nanobot computer add ...`)")
        return
    for name, machine in sorted(machines.items()):
        conn = machine.connection
        where = conn.url or (f"{conn.user}@{conn.host}:{conn.port}" if conn.host else "local ssh")
        typer.echo(f"{name}: {conn.type}/{conn.mode or '-'} {where} timeout={machine.timeout}s")


@client_app.command("remove")
def remove_machine(
    name: str = typer.Argument(..., help="machine name"),
    config: str = typer.Option(None, "--config", "-c", help="agent config path"),
) -> None:
    """Forget a machine in the agent config."""
    loaded = _load_agent(config)
    if name not in loaded.tools.computers:
        _fail(f"unknown machine: {name}")
    del loaded.tools.computers[name]
    written = _save_agent(loaded, config)
    typer.echo(f"removed {name}")
    typer.echo(f"config: {written}")
