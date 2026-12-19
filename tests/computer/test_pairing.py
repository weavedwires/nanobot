from __future__ import annotations

from pathlib import Path

import pytest

from nanobot.computer.pairing import (
    TargetError,
    connect_side,
    listen_side,
    parse_target,
)


def test_target_splits_user_host_port() -> None:
    target = parse_target("danya@box.example:2222")

    assert (target.user, target.host, target.port) == ("danya", "box.example", 2222)
    assert str(target) == "danya@box.example:2222"


def test_target_keeps_defaults_for_an_alias() -> None:
    target = parse_target("ru1")

    assert (target.user, target.host, target.port) == ("", "ru1", 0)
    assert str(target) == "ru1"


def test_target_allows_a_user_or_a_port_alone() -> None:
    assert parse_target("danya@box").port == 0
    assert parse_target("box:2200").user == ""
    assert parse_target("  danya@box:2200  ").host == "box"


@pytest.mark.parametrize("text", ["", "   ", "danya@", "@box", "box:notaport", "box:70000"])
def test_target_rejects_broken_text(text: str) -> None:
    with pytest.raises(TargetError):
        parse_target(text)


def test_connect_side_makes_the_key_and_listen_side_pins_it(tmp_path: Path, monkeypatch) -> None:
    monkeypatch.setenv("HOME", str(tmp_path))

    connection = connect_side("laptop")
    listened = listen_side("nanobot computer host bridge --identity laptop", connection.public)

    assert connection.created is True
    assert connection.key.is_file()
    assert listened.keys_file is not None
    assert listened.added is True
    assert listened.entry.endswith(connection.public)
    again = listen_side("nanobot computer host bridge --identity laptop", connection.public)
    assert again.added is False


def test_listen_side_without_a_key_only_returns_the_hint(tmp_path: Path, monkeypatch) -> None:
    monkeypatch.setenv("HOME", str(tmp_path))

    listened = listen_side("nanobot computer host bridge --identity laptop", None)

    assert listened.keys_file is None
    assert "command=" in listened.entry
    assert not (tmp_path / ".ssh" / "authorized_keys").exists()


def test_bridge_key_may_only_forward_loopback(tmp_path: Path, monkeypatch) -> None:
    monkeypatch.setenv("HOME", str(tmp_path))
    key = "ssh-ed25519 AAAAC3NzaC1lZDI1NTE5AAAAITestComputerKey comp@box"

    listened = listen_side("nanobot computer host bridge --identity laptop", key, forward_loopback=True)

    assert listened.entry is not None
    assert 'permitlisten="127.0.0.1:*"' in listened.entry
    assert "no-port-forwarding" not in listened.entry
    assert 'permitlisten="127.0.0.1:*"' in (tmp_path / ".ssh" / "authorized_keys").read_text()
