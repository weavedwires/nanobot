"""Tray icon and supervisor for the computer side on Windows.

``nanobot computer host setup`` points the HKCU Run entry at this module
(``pythonw -m nanobot.computer.tray``). The tray app owns the server process:
it starts ``nanobot.computer.server``, appends its output to
``~/.nanobot/logs/<name>.log``, restarts it when it exits and exposes the state
in the notification area (status, restart, open log, quit).
"""

from __future__ import annotations

import argparse
import json
import os
import subprocess
import sys
import threading
import time
from datetime import datetime, timezone
from pathlib import Path

UNIT_NAME = "nanobot-computer"
WINDOW_CLASS = "nanobot-computer-tray"
RESTART_DELAY = 5.0

MENU_RESTART = 1
MENU_OPEN_LOG = 2
MENU_QUIT = 3

_WM_TRAY = 0x0400 + 20  # WM_USER + 20
_WM_TICK = 0x0400 + 21  # WM_USER + 21
_STILL_ACTIVE = 259
_handles: list[object] = []


def run_dir() -> Path:
    return Path.home() / ".nanobot" / "run"


def state_path(name: str = UNIT_NAME) -> Path:
    return run_dir() / f"{name}.json"


def log_path(name: str = UNIT_NAME) -> Path:
    return Path.home() / ".nanobot" / "logs" / f"{name}.log"


def window_title(name: str = UNIT_NAME) -> str:
    return f"{WINDOW_CLASS}:{name}"


def read_state(name: str = UNIT_NAME) -> dict | None:
    try:
        payload = json.loads(state_path(name).read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return None
    return payload if isinstance(payload, dict) else None


def _write_state(name: str, payload: dict) -> None:
    target = state_path(name)
    target.parent.mkdir(parents=True, exist_ok=True)
    temporary = target.with_name(target.name + ".tmp")
    temporary.write_text(json.dumps(payload, ensure_ascii=False), encoding="utf-8")
    os.replace(temporary, target)


def pid_alive(pid: int) -> bool:
    if pid <= 0:
        return False
    if sys.platform == "win32":
        import ctypes
        from ctypes import wintypes

        kernel32 = ctypes.windll.kernel32
        kernel32.OpenProcess.restype = wintypes.HANDLE
        kernel32.OpenProcess.argtypes = [wintypes.DWORD, wintypes.BOOL, wintypes.DWORD]
        kernel32.GetExitCodeProcess.argtypes = [wintypes.HANDLE, ctypes.POINTER(wintypes.DWORD)]
        kernel32.CloseHandle.argtypes = [wintypes.HANDLE]
        handle = kernel32.OpenProcess(0x1000, False, pid)  # PROCESS_QUERY_LIMITED_INFORMATION
        if not handle:
            return False
        try:
            code = wintypes.DWORD()
            if not kernel32.GetExitCodeProcess(handle, ctypes.byref(code)):
                return False
            return code.value == _STILL_ACTIVE
        finally:
            kernel32.CloseHandle(handle)
    try:
        os.kill(pid, 0)
    except OSError:
        return False
    return True


class Supervisor:
    """Runs the computer server as a child process and restarts it when it exits."""

    def __init__(
        self,
        *,
        config_path: Path,
        python: str | None = None,
        name: str = UNIT_NAME,
        restart_delay: float = RESTART_DELAY,
        server_command: list[str] | None = None,
    ) -> None:
        self.config_path = config_path
        self.python = python or sys.executable
        self.name = name
        self.restart_delay = restart_delay
        self._server_command = server_command
        self._stop = threading.Event()
        self._restart = threading.Event()
        self._lock = threading.Lock()
        self._server: subprocess.Popen[bytes] | None = None
        self._state = "starting"
        self._server_pid = 0
        self._restarts = 0

    @property
    def state(self) -> str:
        with self._lock:
            return self._state

    @property
    def server_pid(self) -> int:
        with self._lock:
            return self._server_pid

    @property
    def restarts(self) -> int:
        with self._lock:
            return self._restarts

    def describe(self) -> str:
        state = self.state
        if state == "running":
            return f"{state} (server pid {self.server_pid})"
        return state

    def command(self) -> list[str]:
        if self._server_command is not None:
            return list(self._server_command)
        return [self.python, "-m", "nanobot.computer.server", "--config", str(self.config_path)]

    def start(self) -> None:
        threading.Thread(target=self._loop, name="computer-supervisor", daemon=True).start()

    def restart(self) -> None:
        self._restart.set()
        with self._lock:
            server = self._server
        if server is not None and server.poll() is None:
            server.terminate()

    def stop(self, timeout: float = 5.0) -> None:
        self._stop.set()
        self._terminate_current(timeout)

    def _terminate_current(self, timeout: float = 5.0) -> None:
        with self._lock:
            server = self._server
        self._terminate(server, timeout)

    @staticmethod
    def _terminate(server: subprocess.Popen[bytes] | None, timeout: float = 5.0) -> None:
        if server is None or server.poll() is not None:
            return
        server.terminate()
        try:
            server.wait(timeout=timeout)
        except subprocess.TimeoutExpired:
            server.kill()

    def _append_log(self, message: str) -> None:
        target = log_path(self.name)
        try:
            target.parent.mkdir(parents=True, exist_ok=True)
            stamp = datetime.now(timezone.utc).astimezone().isoformat(timespec="seconds")
            with open(target, "ab") as handle:
                handle.write(f"{stamp} [tray] {message}\n".encode("utf-8", errors="replace"))
        except OSError:
            pass

    def _set_state(self, state: str, server_pid: int) -> None:
        with self._lock:
            self._state = state
            self._server_pid = server_pid
            restarts = self._restarts
        _write_state(
            self.name,
            {
                "name": self.name,
                "state": state,
                "server_pid": server_pid,
                "tray_pid": os.getpid(),
                "restarts": restarts,
                "updated": datetime.now(timezone.utc).isoformat(timespec="seconds"),
            },
        )

    def _loop(self) -> None:
        log_path(self.name).parent.mkdir(parents=True, exist_ok=True)
        self._set_state("starting", 0)
        while not self._stop.is_set():
            self._restart.clear()
            flags = getattr(subprocess, "CREATE_NO_WINDOW", 0)
            handle = None
            try:
                handle = open(log_path(self.name), "ab", buffering=0)
                server = subprocess.Popen(
                    self.command(),
                    stdin=subprocess.DEVNULL,
                    stdout=handle,
                    stderr=subprocess.STDOUT,
                    creationflags=flags,
                )
            except OSError as exc:
                self._set_state("failed", 0)
                self._append_log(f"cannot start server: {exc}")
                if self._stop.wait(self.restart_delay):
                    break
                continue
            finally:
                if handle is not None:
                    handle.close()
            with self._lock:
                self._server = server
            self._set_state("running", int(server.pid or 0))
            while server.poll() is None and not self._stop.is_set() and not self._restart.is_set():
                time.sleep(0.2)
            if self._stop.is_set():
                self._terminate(server)
                break
            if self._restart.is_set():
                self._terminate(server)
                self._append_log("server restarted on request")
                continue
            code = server.returncode
            with self._lock:
                self._restarts += 1
            self._set_state("restarting", 0)
            self._append_log(f"server exited with code {code}; restart in {self.restart_delay:.0f}s")
            self._stop.wait(self.restart_delay)
        self._set_state("stopped", 0)


def _icon_source() -> Path | None:
    candidate = Path(__file__).resolve().parent.parent / "cli" / "assets" / "dock-icon.png"
    return candidate if candidate.is_file() else None


def build_icons(name: str = UNIT_NAME) -> dict[str, Path]:
    """Two tray icons (running / idle) with a status dot, written as .ico files."""
    from PIL import Image, ImageDraw

    target = run_dir() / "icons"
    target.mkdir(parents=True, exist_ok=True)
    source = _icon_source()
    icons: dict[str, Path] = {}
    for state, dot in (("running", (46, 204, 113, 255)), ("idle", (149, 165, 166, 255))):
        if source is not None:
            image = Image.open(source).convert("RGBA").resize((64, 64), Image.LANCZOS)
        else:
            image = Image.new("RGBA", (64, 64), (0, 0, 0, 0))
            ImageDraw.Draw(image).ellipse((4, 4, 60, 60), fill=(255, 255, 255, 255))
        draw = ImageDraw.Draw(image)
        draw.ellipse((40, 40, 62, 62), fill=dot, outline=(255, 255, 255, 255), width=2)
        path = target / f"{name}-{state}.ico"
        image.save(path, format="ICO", sizes=[(16, 16), (32, 32), (64, 64)])
        icons[state] = path
    return icons


class TrayApp:
    """Notification-area icon wired to a Supervisor."""

    def __init__(self, supervisor: Supervisor, name: str = UNIT_NAME) -> None:
        self.supervisor = supervisor
        self.name = name
        self._hwnd = 0
        self._icons: dict[str, int] = {}
        self._closing = threading.Event()

    def run(self) -> int:
        if sys.platform != "win32":
            print("nanobot computer tray is Windows-only", file=sys.stderr)
            return 2
        import win32api
        import win32con
        import win32gui

        self._load_icons()
        instance = win32api.GetModuleHandle(None)
        wc = win32gui.WNDCLASS()
        wc.hInstance = instance
        wc.lpszClassName = WINDOW_CLASS
        wc.lpfnWndProc = self._wndproc
        class_atom = win32gui.RegisterClass(wc)
        self._hwnd = win32gui.CreateWindow(
            class_atom,
            window_title(self.name),
            win32con.WS_OVERLAPPEDWINDOW,
            0,
            0,
            0,
            0,
            0,
            0,
            instance,
            None,
        )
        self._add_icon()
        threading.Thread(target=self._tick, name="computer-tray-refresh", daemon=True).start()
        self.supervisor.start()
        try:
            win32gui.PumpMessages()
        finally:
            self._closing.set()
            self.supervisor.stop()
        return 0

    def _tick(self) -> None:
        """Refresh the icon from a thread: win32gui has no SetTimer here."""
        import win32gui

        while not self._closing.wait(1.0):
            if not win32gui.IsWindow(self._hwnd):
                break
            win32gui.PostMessage(self._hwnd, _WM_TICK, 0, 0)

    def _load_icons(self) -> None:
        import win32con
        import win32gui

        for state, path in build_icons(self.name).items():
            self._icons[state] = win32gui.LoadImage(
                0, str(path), win32con.IMAGE_ICON, 0, 0, win32con.LR_LOADFROMFILE
            )

    def _tip(self) -> str:
        state = self.supervisor.state
        return f"nanobot computer — {self.supervisor.describe() if state == 'running' else state}"

    def _notify(self, message: int) -> None:
        import win32gui

        icon = self._icons.get("running" if self.supervisor.state == "running" else "idle")
        win32gui.Shell_NotifyIcon(
            message,
            (
                self._hwnd,
                1,
                win32gui.NIF_MESSAGE | win32gui.NIF_ICON | win32gui.NIF_TIP,
                _WM_TRAY,
                icon,
                self._tip()[:127],
            ),
        )

    def _add_icon(self) -> None:
        import win32gui

        self._notify(win32gui.NIM_ADD)

    def _remove_icon(self) -> None:
        import win32gui

        win32gui.Shell_NotifyIcon(win32gui.NIM_DELETE, (self._hwnd, 1, 0, 0, 0, ""))

    def _refresh(self) -> None:
        import win32gui

        state = "running" if self.supervisor.state == "running" else "idle"
        win32gui.Shell_NotifyIcon(
            win32gui.NIM_MODIFY,
            (
                self._hwnd,
                1,
                win32gui.NIF_ICON | win32gui.NIF_TIP,
                _WM_TRAY,
                self._icons.get(state),
                self._tip()[:127],
            ),
        )

    def _open_log(self) -> None:
        target = log_path(self.name)
        try:
            target.parent.mkdir(parents=True, exist_ok=True)
            if not target.exists():
                target.write_text("", encoding="utf-8")
            os.startfile(str(target))  # type: ignore[attr-defined]
        except OSError:
            pass

    def _show_menu(self) -> None:
        import win32con
        import win32gui

        x, y = win32gui.GetCursorPos()
        menu = win32gui.CreatePopupMenu()
        win32gui.AppendMenu(menu, win32con.MF_STRING | win32con.MF_GRAYED, 0, self._tip())
        win32gui.AppendMenu(menu, win32con.MF_STRING, MENU_RESTART, "Restart")
        win32gui.AppendMenu(menu, win32con.MF_STRING, MENU_OPEN_LOG, "Open log")
        win32gui.AppendMenu(menu, win32con.MF_SEPARATOR, 0, "")
        win32gui.AppendMenu(menu, win32con.MF_STRING, MENU_QUIT, "Quit")
        try:
            win32gui.SetForegroundWindow(self._hwnd)
        except win32gui.error:
            pass
        win32gui.TrackPopupMenu(
            menu, win32con.TPM_LEFTALIGN | win32con.TPM_RIGHTBUTTON, x, y, 0, self._hwnd, None
        )
        win32gui.PostMessage(self._hwnd, win32con.WM_NULL, 0, 0)

    def _command(self, command: int) -> None:
        if command == MENU_RESTART:
            self.supervisor.restart()
        elif command == MENU_OPEN_LOG:
            self._open_log()
        elif command == MENU_QUIT:
            import win32con
            import win32gui

            win32gui.PostMessage(self._hwnd, win32con.WM_CLOSE, 0, 0)

    def _wndproc(self, hwnd: int, msg: int, wparam: int, lparam: int) -> int:
        import win32con
        import win32gui

        if msg == _WM_TRAY:
            if lparam in (win32con.WM_RBUTTONUP, win32con.WM_CONTEXTMENU):
                self._show_menu()
            elif lparam == win32con.WM_LBUTTONDBLCLK:
                self._open_log()
            return 0
        if msg == win32con.WM_TIMER or msg == _WM_TICK:
            self._refresh()
            return 0
        if msg == win32con.WM_COMMAND:
            self._command(wparam & 0xFFFF)
            return 0
        if msg == win32con.WM_CLOSE:
            self.supervisor.stop()
            win32gui.DestroyWindow(hwnd)
            return 0
        if msg == win32con.WM_DESTROY:
            self._remove_icon()
            win32gui.PostQuitMessage(0)
            return 0
        return win32gui.DefWindowProc(hwnd, msg, wparam, lparam)


def _log_line(name: str, message: str) -> None:
    try:
        target = log_path(name)
        target.parent.mkdir(parents=True, exist_ok=True)
        stamp = datetime.now(timezone.utc).astimezone().isoformat(timespec="seconds")
        with open(target, "ab") as handle:
            handle.write(f"{stamp} [tray] {message}\n".encode("utf-8", errors="replace"))
    except OSError:
        pass


def _run_tray(args: argparse.Namespace) -> int:
    import win32api
    import win32event

    from nanobot.computer.config import config_path

    # The mutex must stay open for the lifetime of the tray process.
    _handles.append(win32event.CreateMutex(None, False, f"Local\\{args.name}-tray"))
    if win32api.GetLastError() == 183:  # ERROR_ALREADY_EXISTS
        return 0
    supervisor = Supervisor(config_path=config_path(args.config), name=args.name)
    _log_line(args.name, f"tray started, pid={os.getpid()}")
    try:
        return TrayApp(supervisor, name=args.name).run()
    finally:
        _log_line(args.name, "tray exited")


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(prog="nanobot computer tray")
    parser.add_argument("--config", default=None, help="path to computer.json")
    parser.add_argument("--name", default=UNIT_NAME, help="service or launcher name")
    args = parser.parse_args(argv)
    if sys.platform != "win32":
        print("nanobot computer tray is Windows-only", file=sys.stderr)
        return 2
    from nanobot.computer.config import ComputerConfigError, load_config

    try:
        load_config(args.config)
    except ComputerConfigError as exc:
        _log_line(args.name, f"cannot load config: {exc}")
        print(f"error: {exc}", file=sys.stderr)
        return 2

    try:
        return _run_tray(args)
    except Exception:  # noqa: BLE001 - pythonw swallows the traceback otherwise
        import traceback

        _log_line(args.name, "tray crashed:\n" + traceback.format_exc())
        return 1


if __name__ == "__main__":
    raise SystemExit(main())
