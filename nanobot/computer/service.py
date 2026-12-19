"""Install and control the computer side as a per-user system service."""

from __future__ import annotations

import shutil
import subprocess
import sys
from pathlib import Path

UNIT_NAME = "nanobot-computer"


class ServiceError(RuntimeError):
    """Raised when the service cannot be installed or controlled."""


def unit_path(name: str = UNIT_NAME) -> Path:
    return Path.home() / ".config" / "systemd" / "user" / f"{name}.service"


def _systemd_quote(value: str) -> str:
    return '"' + value.replace("\\", "\\\\").replace('"', '\\"') + '"'


def render_unit(*, config_path: Path, python: str, name: str = UNIT_NAME) -> str:
    workdir = Path.home()
    return "\n".join(
        [
            "[Unit]",
            f"Description=nanobot computer side ({name}): file and shell tools over MCP",
            "After=network-online.target",
            "Wants=network-online.target",
            "",
            "[Service]",
            "Type=simple",
            f"WorkingDirectory={workdir}",
            f"ExecStart={_systemd_quote(python)} -m nanobot.computer.server --config {_systemd_quote(str(config_path))}",
            "Restart=on-failure",
            "RestartSec=5",
            "Environment=PYTHONUNBUFFERED=1",
            "",
            "[Install]",
            "WantedBy=default.target",
            "",
        ]
    )


def _systemctl(*args: str, check: bool = True) -> subprocess.CompletedProcess[str]:
    if not shutil.which("systemctl"):
        raise ServiceError("systemctl not found: this platform has no systemd user services")
    result = subprocess.run(
        ["systemctl", "--user", *args],
        capture_output=True,
        text=True,
    )
    if check and result.returncode != 0:
        message = (result.stderr or result.stdout).strip() or f"systemctl {' '.join(args)} failed"
        raise ServiceError(message)
    return result


def authorized_key_hint(
    command: str,
    public_key: str = "ssh-ed25519 AAAA… user@host",
    *,
    forward_loopback: bool = False,
    open_loopback: bool = False,
) -> str:
    """An authorized_keys entry whose key may only run ``command``."""
    escaped = command.replace("\\", "\\\\").replace('"', '\\"')
    if forward_loopback:
        forwarding = 'permitlisten="127.0.0.1:*"'
    elif open_loopback:
        forwarding = 'permitopen="127.0.0.1:*"'
    else:
        forwarding = "no-port-forwarding"
    options = (
        f'command="{escaped}",no-pty,{forwarding},no-agent-forwarding,no-X11-forwarding'
    )
    return f"{options} {public_key}"


def server_command(config_path: Path, python: str) -> str:
    """What the bot's key runs on a computer whose sshd listens for it."""
    return f"{python} -m nanobot.computer.server --stdio --config {config_path}"


def force_command_hint(config_path: Path, python: str) -> str:
    """authorized_keys entry that lets the bot's key run only the stdio server."""
    return authorized_key_hint(server_command(config_path, python), open_loopback=True)


def bridge_command(identity: str) -> str:
    """What a computer's key runs on the bot: the bridge of that one computer."""
    binary = shutil.which("nanobot") or "nanobot"
    return f"{binary} computer host bridge --identity {identity}"


def bridge_command_hint(identity: str) -> str:
    """authorized_keys entry for the key a computer dials the bot with: its bridge."""
    return authorized_key_hint(bridge_command(identity), forward_loopback=True)


def install(*, config_path: Path, python: str | None = None, name: str = UNIT_NAME,
            start_now: bool = True) -> Path:
    interpreter = python or sys.executable
    target = unit_path(name)
    target.parent.mkdir(parents=True, exist_ok=True)
    target.write_text(render_unit(config_path=config_path, python=interpreter, name=name), encoding="utf-8")
    _systemctl("daemon-reload")
    _systemctl("enable", f"{name}.service")
    if start_now:
        _systemctl("restart", f"{name}.service")
    return target


def uninstall(*, name: str = UNIT_NAME, remove_unit: bool = True) -> Path:
    target = unit_path(name)
    _systemctl("stop", f"{name}.service", check=False)
    _systemctl("disable", f"{name}.service", check=False)
    if remove_unit and target.exists():
        target.unlink()
    _systemctl("daemon-reload", check=False)
    return target


def control(action: str, *, name: str = UNIT_NAME) -> str:
    if action not in {"start", "stop", "restart", "status"}:
        raise ServiceError(f"unknown action: {action}")
    if action == "status":
        result = _systemctl("status", "--no-pager", "--lines", "20", f"{name}.service", check=False)
        return (result.stdout or result.stderr).strip()
    _systemctl(action, f"{name}.service")
    return f"{action}: ok"
