from __future__ import annotations

import stat
from pathlib import Path

import pytest

from nanobot.computer.keys import (
    IdentityError,
    ensure_key,
    install_authorized_key,
    normalize_public_key,
)


def test_ensure_key_creates_one_key_per_identity(tmp_path: Path, monkeypatch) -> None:
    monkeypatch.setenv("HOME", str(tmp_path))

    first_path, first_public, created = ensure_key("laptop")
    second_path, second_public, again = ensure_key("laptop")
    other_path, other_public, _ = ensure_key("box")

    assert created is True
    assert again is False
    assert first_path == second_path
    assert first_public == second_public
    assert first_path != other_path
    assert first_public != other_public
    assert first_public.startswith("ssh-ed25519 ")
    assert stat.S_IMODE(first_path.stat().st_mode) == 0o600


def test_key_names_are_plain_identities(tmp_path: Path, monkeypatch) -> None:
    monkeypatch.setenv("HOME", str(tmp_path))

    with pytest.raises(IdentityError):
        ensure_key("../escape")


def test_normalize_public_key_drops_options() -> None:
    key = "ssh-ed25519 AAAAC3NzaC1lZDI1NTE5AAAAITest user@box"

    assert normalize_public_key(f'command="x",no-pty {key}') == key
    assert normalize_public_key(f"  {key}\n") == key


def test_normalize_public_key_rejects_garbage() -> None:
    with pytest.raises(IdentityError):
        normalize_public_key("not-a-key")


def test_install_authorized_key_pins_the_command_once(tmp_path: Path, monkeypatch) -> None:
    monkeypatch.setenv("HOME", str(tmp_path))
    key = "ssh-ed25519 AAAAC3NzaC1lZDI1NTE5AAAAITest comp@box"

    path, added = install_authorized_key("nanobot computer host bridge --identity box", key)
    _, again = install_authorized_key("nanobot computer host bridge --identity box", key)

    assert added is True
    assert again is False
    lines = path.read_text(encoding="utf-8").splitlines()
    assert len(lines) == 1
    assert lines[0].startswith('command="nanobot computer host bridge --identity box"')
    assert "no-pty" in lines[0]
    assert lines[0].endswith(key)
    assert stat.S_IMODE(path.stat().st_mode) == 0o600


def test_install_authorized_key_keeps_existing_entries(tmp_path: Path, monkeypatch) -> None:
    monkeypatch.setenv("HOME", str(tmp_path))
    path = tmp_path / ".ssh" / "authorized_keys"
    path.parent.mkdir(mode=0o700)
    path.write_text("ssh-ed25519 AAAAC3NzaC1lZDI1NTE5AAAAIOldUser me@host", encoding="utf-8")
    key = "ssh-ed25519 AAAAC3NzaC1lZDI1NTE5AAAAITest comp@box"

    install_authorized_key("cmd", key)

    lines = path.read_text(encoding="utf-8").splitlines()
    assert lines[0].startswith("ssh-ed25519 ")
    assert lines[1].startswith('command="cmd"')
