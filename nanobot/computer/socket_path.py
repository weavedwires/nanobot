"""Where the bridge publishes an incoming ssh channel.

The path is an implementation detail: one computer per user, so one socket per
user, derived from the runtime directory rather than configured.
"""

from __future__ import annotations

import os
import tempfile
from pathlib import Path

SOCKET_NAME = "bridge.sock"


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


def default_socket_path() -> Path:
    return socket_dir() / SOCKET_NAME
