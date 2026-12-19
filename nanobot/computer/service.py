"""Install and control the computer side as a per-user service (systemd on Linux, a tray app on Windows)."""

from __future__ import annotations

import os
import shutil
import subprocess
import sys
import time
from pathlib import Path

UNIT_NAME = "nanobot-computer"


class ServiceError(RuntimeError):
    """Raised when the service cannot be installed or controlled."""


def _is_windows() -> bool:
    return sys.platform == "win32"


def unit_path(name: str = UNIT_NAME) -> Path:
    return Path.home() / ".config" / "systemd" / "user" / f"{name}.service"


def legacy_vbs_path(name: str = UNIT_NAME) -> Path:
    return Path.home() / ".nanobot" / f"{name}.vbs"


def legacy_cmd_path(name: str = UNIT_NAME) -> Path:
    return Path.home() / ".nanobot" / f"{name}.cmd"


def startup_path(name: str = UNIT_NAME) -> Path:
    appdata = os.environ.get("APPDATA")
    root = Path(appdata) if appdata else Path.home() / "AppData" / "Roaming"
    return root / "Microsoft" / "Windows" / "Start Menu" / "Programs" / "Startup" / f"{name}.cmd"


def state_file(name: str = UNIT_NAME) -> Path:
    return Path.home() / ".nanobot" / "run" / f"{name}.json"


def _windowless(python: str) -> str:
    candidate = Path(python).with_name("pythonw.exe")
    return str(candidate) if _is_windows() and candidate.is_file() else python


def windows_command(*, config_path: Path, python: str, name: str = UNIT_NAME) -> list[str]:
    """The tray supervisor: it starts the server and keeps it running."""
    return [_windowless(python), "-m", "nanobot.computer.tray", "--config", str(config_path), "--name", name]


def windows_run_value(*, config_path: Path, python: str, name: str = UNIT_NAME) -> str:
    """HKCU Run command: starts the tray app at logon without a console window."""
    return subprocess.list2cmdline(windows_command(config_path=config_path, python=python, name=name))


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


def _spawn_detached(command: list[str]) -> None:
    flags = (
        getattr(subprocess, "DETACHED_PROCESS", 0)
        | getattr(subprocess, "CREATE_NEW_PROCESS_GROUP", 0)
        | getattr(subprocess, "CREATE_NO_WINDOW", 0)
    )
    subprocess.Popen(
        command,
        stdin=subprocess.DEVNULL,
        stdout=subprocess.DEVNULL,
        stderr=subprocess.DEVNULL,
        creationflags=flags,
        close_fds=True,
    )


def _close_tray(name: str, timeout: float = 10.0) -> bool:
    """Ask the running tray app to quit; it stops the server on WM_CLOSE."""
    import win32con
    import win32gui

    from nanobot.computer.tray import WINDOW_CLASS, window_title

    hwnd = win32gui.FindWindow(WINDOW_CLASS, window_title(name))
    if not hwnd:
        return False
    win32gui.PostMessage(hwnd, win32con.WM_CLOSE, 0, 0)
    deadline = time.monotonic() + timeout
    while time.monotonic() < deadline and win32gui.IsWindow(hwnd):
        time.sleep(0.1)
    return True


def _windows_status(name: str) -> str:
    from nanobot.computer.tray import pid_alive, read_state

    state = read_state(name)
    if not state:
        return "not running (no tray state)"
    if not pid_alive(int(state.get("tray_pid") or 0)):
        return "not running (tray is gone)"
    line = f"{state.get('state')}"
    if state.get("server_pid"):
        line += f" (server pid {state.get('server_pid')})"
    if state.get("restarts"):
        line += f", restarts {state.get('restarts')}"
    return line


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
        _register_run(
            name,
            windows_run_value(config_path=config_path, python=interpreter, name=name),
        )
        for stale in (legacy_vbs_path(name), legacy_cmd_path(name), startup_path(name)):
            if stale.exists():
                stale.unlink()
        if start_now:
            _spawn_detached(windows_command(config_path=config_path, python=interpreter, name=name))
        return config_path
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
        _close_tray(name)
        _unregister_run(name)
        for stale in (legacy_vbs_path(name), legacy_cmd_path(name), startup_path(name)):
            if remove_unit and stale.exists():
                stale.unlink()
        return state_file(name)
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
        if action == "status":
            return _windows_status(name)
        if action in {"stop", "restart"}:
            closed = _close_tray(name)
            if action == "stop":
                return "stop: ok" if closed else "stop: already stopped"
        from nanobot.computer.config import config_path

        command = windows_command(config_path=config_path(), python=sys.executable, name=name)
        _spawn_detached(command)
        return f"{action}: ok"
    if action == "status":
        result = _systemctl("status", "--no-pager", "--lines", "20", f"{name}.service", check=False)
        return (result.stdout or result.stderr).strip()
    _systemctl(action, f"{name}.service")
    return f"{action}: ok"
