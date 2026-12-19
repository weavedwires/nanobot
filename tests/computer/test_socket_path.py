from __future__ import annotations

import os
import sys
from pathlib import Path

import pytest

from nanobot.computer import socket_path

pytestmark = pytest.mark.skipif(
    sys.platform == "win32", reason="the bridge socket is a unix socket"
)


def test_socket_lives_in_the_user_runtime_dir(monkeypatch, tmp_path: Path) -> None:
    monkeypatch.setenv("XDG_RUNTIME_DIR", str(tmp_path))

    path = socket_path.default_socket_path()

    assert path == tmp_path / "nanobot-computer" / "bridge.sock"


def test_socket_falls_back_when_the_runtime_dir_is_absent(monkeypatch, tmp_path: Path) -> None:
    monkeypatch.delenv("XDG_RUNTIME_DIR", raising=False)
    monkeypatch.setattr(socket_path.Path, "is_dir", lambda self: False, raising=False)

    path = socket_path.default_socket_path()

    assert path.name == "bridge.sock"
    assert f"nanobot-computer-{os.getuid()}" in str(path)


def test_both_sides_derive_the_same_path(monkeypatch, tmp_path: Path) -> None:
    monkeypatch.setenv("XDG_RUNTIME_DIR", str(tmp_path))

    assert socket_path.socket_dir() / "bridge.sock" == socket_path.default_socket_path()


def test_each_computer_gets_its_own_socket(monkeypatch, tmp_path: Path) -> None:
    monkeypatch.setenv("XDG_RUNTIME_DIR", str(tmp_path))

    first = socket_path.socket_path("laptop")
    second = socket_path.socket_path("box")

    assert first == tmp_path / "nanobot-computer" / "laptop.sock"
    assert first != second
    assert socket_path.socket_path() == socket_path.default_socket_path()


def test_identities_accept_any_script_but_no_path_syntax(monkeypatch, tmp_path: Path) -> None:
    monkeypatch.setenv("XDG_RUNTIME_DIR", str(tmp_path))
    name = "Isp\u0430R\u0435n\u0438\u0435-M\u043el\u043ek\u0430"

    assert socket_path.check_identity(name) == name
    assert socket_path.socket_path(name).name == f"{name}.sock"
    for bad in ("", "-x", "a b", "../escape", "a/b", ".hidden"):
        with pytest.raises(ValueError):
            socket_path.check_identity(bad)
