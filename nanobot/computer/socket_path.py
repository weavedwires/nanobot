"""Where the bridge publishes an incoming ssh channel.

The path is an implementation detail: one computer per user, so one socket per
user, derived from the runtime directory rather than configured.
"""

from __future__ import annotations

import os
import tempfile
import unicodedata
from pathlib import Path

SOCKET_NAME = "bridge.sock"


def check_identity(identity: str) -> str:
    """Computer names: letters/digits of any script plus '.', '_', '-'."""
    if not identity or not identity[0].isalnum():
        raise ValueError(f"bad computer name: {identity!r} (letters, digits, '.', '_', '-')")
    for ch in identity:
        if ch.isalnum() or ch in "._-" or unicodedata.category(ch).startswith("M"):
            continue
        raise ValueError(f"bad computer name: {identity!r} (letters, digits, '.', '_', '-')")
    return identity


def socket_dir() -> Path:
    """Per-user runtime directory that both the bridge and the attach side agree on."""
    uid = os.getuid()
    runtime = os.environ.get("XDG_RUNTIME_DIR", "").strip()
    if runtime and Path(runtime).is_dir():
        return Path(runtime) / "nanobot-computer"
    system_runtime = Path(f"/run/user/{uid}")
    if system_runtime.is_dir():
        return system_runtime / "nanobot-computer"
    return Path(tempfile.gettempdir()) / f"nanobot-computer-{uid}"


def socket_path(identity: str | None = None) -> Path:
    """Each computer dialing the bot gets its own socket, named after it."""
    name = f"{check_identity(identity)}.sock" if identity else SOCKET_NAME
    return socket_dir() / name


def default_socket_path() -> Path:
    return socket_path()
