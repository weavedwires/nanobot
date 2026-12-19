"""Install and control the computer side as a per-user service (systemd on Linux, a logon launcher on Windows)."""

from __future__ import annotations

import os
import shutil
import subprocess
import sys
from pathlib import Path

UNIT_NAME = "nanobot-computer"


class ServiceError(RuntimeError):
    """Raised when the service cannot be installed or controlled."""


def _is_windows() -> bool:
    return sys.platform == "win32"


def unit_path(name: str = UNIT_NAME) -> Path:
    return Path.home() / ".config" / "systemd" / "user" / f"{name}.service"


def launcher_path(name: str = UNIT_NAME) -> Path:
    return Path.home() / ".nanobot" / f"{name}.vbs"


def legacy_cmd_path(name: str = UNIT_NAME) -> Path:
    return Path.home() / ".nanobot" / f"{name}.cmd"


def startup_path(name: str = UNIT_NAME) -> Path:
    appdata = os.environ.get("APPDATA")
    root = Path(appdata) if appdata else Path.home() / "AppData" / "Roaming"
    return root / "Microsoft" / "Windows" / "Start Menu" / "Programs" / "Startup" / f"{name}.cmd"


def _windowless(python: str) -> str:
    candidate = Path(python).with_name("pythonw.exe")
    return str(candidate) if _is_windows() and candidate.is_file() else python


def render_windows_launcher(*, config_path: Path, python: str, name: str = UNIT_NAME) -> str:
    """VBScript that runs the server with a hidden console (no window at logon)."""
    command = f'"{_windowless(python)}" -m nanobot.computer.server --config "{config_path}"'
    escaped = command.replace('"', '""')
    return (
        f"' nanobot computer side ({name}): file and shell tools over MCP\r\n"
        'Set shell = CreateObject("WScript.Shell")\r\n'
        f'shell.Run "{escaped}", 0, False\r\n'
    )


def windows_run_value(vbs: Path) -> str:
    return f'wscript.exe "{vbs}"'


def _register_run(name: str, value: str) -> None:
    import winreg

    key = winreg.CreateKey(winreg.HKEY_CURRENT_USER, r"Software\Microsoft\Windows\CurrentVersion\Run")
    try:
        winreg.SetValueEx(key, name, 0, winreg.REG_SZ, value)
    finally:
        winreg.CloseKey(key)


def _unregister_run(name: str) -> None:
    import winreg

    try:
        key = winreg.OpenKey(winreg.HKEY_CURRENT_USER, r"Software\Microsoft\Windows\CurrentVersion\Run", 0, winreg.KEY_SET_VALUE)
    except OSError:
        return
    try:
        winreg.DeleteValue(key, name)
    except OSError:
        pass
    finally:
        winreg.CloseKey(key)


def _spawn_detached(launcher: Path) -> None:
    flags = (
        getattr(subprocess, "DETACHED_PROCESS", 0)
        | getattr(subprocess, "CREATE_NEW_PROCESS_GROUP", 0)
        | getattr(subprocess, "CREATE_NO_WINDOW", 0)
    )
    subprocess.Popen(
        ["wscript.exe", str(launcher)],
        stdin=subprocess.DEVNULL,
        stdout=subprocess.DEVNULL,
        stderr=subprocess.DEVNULL,
        creationflags=flags,
        close_fds=True,
    )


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
    if _is_windows():
        launcher = launcher_path(name)
        launcher.parent.mkdir(parents=True, exist_ok=True)
        launcher.write_text(
            render_windows_launcher(config_path=config_path, python=interpreter, name=name),
            encoding="utf-8",
        )
        _register_run(name, windows_run_value(launcher))
        for stale in (legacy_cmd_path(name), startup_path(name)):
            if stale.exists():
                stale.unlink()
        if start_now:
            _spawn_detached(launcher)
        return launcher
    target = unit_path(name)
    target.parent.mkdir(parents=True, exist_ok=True)
    target.write_text(render_unit(config_path=config_path, python=interpreter, name=name), encoding="utf-8")
    _systemctl("daemon-reload")
    _systemctl("enable", f"{name}.service")
    if start_now:
        _systemctl("restart", f"{name}.service")
    return target


def uninstall(*, name: str = UNIT_NAME, remove_unit: bool = True) -> Path:
    if _is_windows():
        launcher = launcher_path(name)
        if remove_unit and launcher.exists():
            launcher.unlink()
        _unregister_run(name)
        for stale in (legacy_cmd_path(name), startup_path(name)):
            if remove_unit and stale.exists():
                stale.unlink()
        return launcher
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
    if _is_windows():
        launcher = launcher_path(name)
        if action in {"start", "restart"}:
            if not launcher.is_file():
                raise ServiceError(
                    f"no launcher at {launcher}: run `nanobot computer host setup` first"
                )
            _spawn_detached(launcher)
            return f"{action}: ok"
        raise ServiceError(
            "Windows has no supervisor for the computer side: check the python process "
            "(Task Manager) or the listen port, and end it there to stop"
        )
    if action == "status":
        result = _systemctl("status", "--no-pager", "--lines", "20", f"{name}.service", check=False)
        return (result.stdout or result.stderr).strip()
    _systemctl(action, f"{name}.service")
    return f"{action}: ok"
