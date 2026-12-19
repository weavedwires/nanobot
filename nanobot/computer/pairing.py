"""Mirror ssh pairing used by both sides: ``connect`` dials, ``listen`` keeps sshd."""

from __future__ import annotations

from dataclasses import dataclass
from pathlib import Path

from nanobot.computer.keys import ensure_key, install_authorized_key, normalize_public_key
from nanobot.computer.service import authorized_key_hint


class TargetError(ValueError):
    """Raised when an ssh target is not ``[user@]host[:port]`` or an alias."""


@dataclass(frozen=True)
class SshTarget:
    user: str = ""
    host: str = ""
    port: int = 0

    def __str__(self) -> str:
        user = f"{self.user}@" if self.user else ""
        port = f":{self.port}" if self.port else ""
        return f"{user}{self.host}{port}"


def parse_target(text: str) -> SshTarget:
    """Naive split: ``user@`` first, then ``:port``; the rest is a host or an ssh alias."""
    raw = text.strip()
    if not raw:
        raise TargetError("empty ssh target: pass user@host:port or an ssh alias")
    user = ""
    rest = raw
    if "@" in rest:
        user, _, rest = rest.partition("@")
        if not user:
            raise TargetError(f"missing user before @ in target {text!r}")
    host = rest
    port = 0
    if ":" in rest:
        host, _, raw_port = rest.rpartition(":")
        if not raw_port.isdigit():
            raise TargetError(f"bad ssh port in target {text!r}")
        port = int(raw_port)
    if not host:
        raise TargetError(f"missing host in target {text!r}")
    if port and not 1 <= port <= 65535:
        raise TargetError(f"ssh port out of range in target {text!r}")
    return SshTarget(user=user, host=host, port=port)


@dataclass(frozen=True)
class Listening:
    keys_file: Path | None
    added: bool
    entry: str


def listen_side(
    command: str,
    public_key: str | None,
    *,
    forward_loopback: bool = False,
    open_loopback: bool = False,
) -> Listening:
    """Pin the peer's key to ``command``; without a key, only the hint comes back."""
    if not public_key or not public_key.strip():
        hint = authorized_key_hint(
            command, forward_loopback=forward_loopback, open_loopback=open_loopback,
        )
        return Listening(None, False, hint)
    key = normalize_public_key(public_key)
    keys_file, added = install_authorized_key(
        command, key, forward_loopback=forward_loopback, open_loopback=open_loopback,
    )
    entry = authorized_key_hint(
        command, key, forward_loopback=forward_loopback, open_loopback=open_loopback,
    )
    return Listening(keys_file, added, entry)


@dataclass(frozen=True)
class Connecting:
    key: Path
    public: str
    created: bool


def connect_side(identity: str) -> Connecting:
    """This side's own keypair for the peer."""
    key, public, created = ensure_key(identity)
    return Connecting(key, public, created)
