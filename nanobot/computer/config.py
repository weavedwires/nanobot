"""Standalone configuration for `nanobot computer serve`.

The computer side is configured by its own file, not by the agent's config.json: a remote
machine has no agent config and must not need one.
"""

from __future__ import annotations

import json
import os
import secrets
from dataclasses import asdict, dataclass, field
from pathlib import Path
from typing import Literal, cast

DEFAULT_LISTEN = "127.0.0.1"
DEFAULT_PORT = 8380
CONFIG_FILENAME = "computer.json"

ConnectionType = Literal["http", "https", "ssh"]
SshMode = Literal["listen", "connect"]


class ComputerConfigError(ValueError):
    """Raised when the computer side configuration cannot be used."""


@dataclass
class TlsConfig:
    enabled: bool = False
    certfile: str = ""
    keyfile: str = ""


@dataclass
class SshConfig:
    """Both ssh roles are described here; ``mode`` decides which half is used.

    ``listen`` keeps an sshd on this side: ``listen_port`` is its port and
    ``command`` is what a peer is allowed to run (published as ForceCommand).
    ``connect`` dials the peer: ``host``/``user``/``port``/``identity_file``.

    MCP roles are fixed and independent of the ssh role: the bot is always the
    MCP client, the computer always the MCP server.
    """

    mode: SshMode | None = None
    listen_port: int = 22  # listen: sshd port on this side
    command: list[str] = field(default_factory=list)  # connect: what to run on the peer
    host: str = ""  # connect: peer address or ssh config alias
    user: str = ""  # connect: peer login; empty = from the ssh config
    port: int = 0  # connect: ssh port; 0 = from the ssh config
    identity_file: str = ""  # connect: optional key
    options: list[str] = field(default_factory=list)


@dataclass
class ConnectionConfig:
    type: ConnectionType = "http"
    listen: str = DEFAULT_LISTEN
    port: int = DEFAULT_PORT
    tls: TlsConfig = field(default_factory=TlsConfig)
    ssh: SshConfig = field(default_factory=SshConfig)

    @property
    def http_port(self) -> int:
        return int(self.port)


@dataclass
class ComputerConfig:
    token: str = ""
    workspace: str = field(default_factory=lambda: str(Path.home()))
    connection: ConnectionConfig = field(default_factory=ConnectionConfig)

    def validate(self) -> None:
        if self.connection.type in {"http", "https"} and not str(self.token or "").strip():
            raise ComputerConfigError(
                "token is required: run `nanobot computer init` and use the generated one"
            )
        if not str(self.workspace or "").strip():
            raise ComputerConfigError("workspace directory is required")
        if not Path(self.workspace).expanduser().is_dir():
            raise ComputerConfigError(f"workspace directory does not exist: {self.workspace}")

        conn = self.connection
        if conn.type not in {"http", "https", "ssh"}:
            raise ComputerConfigError(f"connection.type must be http, https or ssh, got {conn.type!r}")
        if not str(conn.listen or "").strip():
            raise ComputerConfigError("connection.listen address is required")
        if not 1 <= int(conn.port) <= 65535:
            raise ComputerConfigError(f"connection.port out of range: {conn.port}")
        if conn.type == "https" or conn.tls.enabled:
            for label, value in (("certfile", conn.tls.certfile), ("keyfile", conn.tls.keyfile)):
                if not str(value or "").strip():
                    raise ComputerConfigError(f"connection.tls.{label} is required for https")
                if not Path(value).expanduser().is_file():
                    raise ComputerConfigError(f"connection.tls.{label} not found: {value}")

        if conn.type == "ssh":
            ssh = conn.ssh
            if ssh.mode is None:
                raise ComputerConfigError("connection.ssh.mode is required for ssh (listen or connect)")
            if ssh.mode not in {"listen", "connect"}:
                raise ComputerConfigError(f"connection.ssh.mode must be listen or connect, got {ssh.mode!r}")
            if not 1 <= int(ssh.listen_port) <= 65535:
                raise ComputerConfigError(f"connection.ssh.listen_port out of range: {ssh.listen_port}")
            if ssh.mode == "connect":
                if not ssh.host.strip():
                    raise ComputerConfigError("connection.ssh.host is required when the computer dials the bot")
                if ssh.port and not 1 <= int(ssh.port) <= 65535:
                    raise ComputerConfigError(f"connection.ssh.port out of range: {ssh.port}")
                if not ssh.command:
                    raise ComputerConfigError(
                        "connection.ssh.command is required when the computer dials the bot "
                        "(the bot runs it; use `nanobot computer bridge`)"
                    )

    @property
    def workspace_path(self) -> Path:
        return Path(self.workspace).expanduser().resolve()

    @property
    def is_loopback(self) -> bool:
        return self.connection.listen in {"127.0.0.1", "::1", "localhost"}

    def as_dict(self, *, hide_token: bool = False) -> dict[str, object]:
        payload = asdict(self)
        if hide_token and payload.get("token"):
            payload["token"] = f"{str(payload['token'])[:6]}…"
        return payload


def config_path(explicit: str | Path | None = None) -> Path:
    if explicit:
        return Path(explicit).expanduser()
    override = os.environ.get("NANOBOT_COMPUTER_CONFIG", "").strip()
    if override:
        return Path(override).expanduser()
    return Path.home() / ".nanobot" / CONFIG_FILENAME


def generate_token() -> str:
    return secrets.token_urlsafe(32)


def _as_bool(value: object) -> bool:
    return bool(value)


def _as_mapping(value: object) -> dict[str, object]:
    return cast(dict[str, object], value) if isinstance(value, dict) else {}


def _as_text(value: object, default: str = "") -> str:
    return str(value) if value not in (None, "") else default


def _as_int(value: object, default: int) -> int:
    try:
        return int(str(value))
    except (TypeError, ValueError):
        return default


def _as_text_list(value: object) -> list[str]:
    return [str(item) for item in cast(list[object], value)] if isinstance(value, list) else []


def load_config(path: str | Path | None = None) -> ComputerConfig:
    target = config_path(path)
    try:
        parsed: object = json.loads(target.read_text(encoding="utf-8"))
    except FileNotFoundError as exc:
        raise ComputerConfigError(
            f"no computer config at {target}: run `nanobot computer init`"
        ) from exc
    except json.JSONDecodeError as exc:
        raise ComputerConfigError(f"{target} is not valid JSON: {exc}") from exc
    if not isinstance(parsed, dict):
        raise ComputerConfigError(f"{target} must contain a JSON object")

    raw = cast(dict[str, object], parsed)
    connection_raw = raw.get("connection")
    if connection_raw is not None and not isinstance(connection_raw, dict):
        raise ComputerConfigError("connection must be a JSON object")
    conn = cast(dict[str, object], connection_raw) if isinstance(connection_raw, dict) else {}
    ssh = _as_mapping(conn.get("ssh"))
    tls = _as_mapping(conn.get("tls"))

    mode_value = ssh.get("mode")
    config = ComputerConfig(
        token=_as_text(raw.get("token")),
        workspace=_as_text(raw.get("workspace")) or str(Path.home()),
        connection=ConnectionConfig(
            type=cast(ConnectionType, _as_text(conn.get("type"), "http")),
            listen=_as_text(conn.get("listen"), DEFAULT_LISTEN),
            port=_as_int(conn.get("port"), DEFAULT_PORT),
            ssh=SshConfig(
                mode=cast("SshMode | None", str(mode_value)) if mode_value else None,
                listen_port=_as_int(ssh.get("listen_port"), 22),
                command=_as_text_list(ssh.get("command")),
                host=_as_text(ssh.get("host")),
                user=_as_text(ssh.get("user")),
                port=_as_int(ssh.get("port"), 0),
                identity_file=_as_text(ssh.get("identity_file")),
                options=_as_text_list(ssh.get("options")),
            ),
            tls=TlsConfig(
                enabled=_as_bool(tls.get("enabled")),
                certfile=_as_text(tls.get("certfile")),
                keyfile=_as_text(tls.get("keyfile")),
            ),
        ),
    )
    config.validate()
    return config


def write_config(config: ComputerConfig, path: str | Path | None = None, *, force: bool = False) -> Path:
    target = config_path(path)
    target.parent.mkdir(parents=True, exist_ok=True)
    if target.exists() and not force:
        raise ComputerConfigError(
            f"config already exists: {target} (use --force to overwrite and rotate the token)"
        )
    target.write_text(json.dumps(config.as_dict(), indent=2) + "\n", encoding="utf-8")
    target.chmod(0o600)
    return target


def init_config(path: str | Path | None = None, *, listen: str | None = None,
                port: int | None = None, workspace: str | None = None,
                connection_type: ConnectionType = "http",
                ssh_mode: SshMode | None = None,
                force: bool = False) -> tuple[Path, ComputerConfig]:
    config = ComputerConfig(
        token=generate_token() if connection_type != "ssh" else "",
        workspace=str(workspace or Path.home()),
        connection=ConnectionConfig(
            type=connection_type,
            listen=listen or DEFAULT_LISTEN,
            port=int(port or DEFAULT_PORT),
            ssh=SshConfig(mode=ssh_mode),
        ),
    )
    config.validate()
    target = write_config(config, path, force=force)
    return target, config
