"""Dedicated ssh identities for `nanobot computer`: one keypair per remote computer."""

from __future__ import annotations

import shutil
import subprocess
from pathlib import Path

from nanobot.computer.service import authorized_key_hint
from nanobot.computer.socket_path import check_identity

KEY_TYPES = ("ssh-ed25519", "ssh-rsa")


class IdentityError(ValueError):
    """Raised when a computer name or a public key cannot be used."""


def keys_dir() -> Path:
    return Path.home() / ".nanobot" / "computer" / "keys"


def key_path(identity: str) -> Path:
    try:
        name = check_identity(identity)
    except ValueError as exc:
        raise IdentityError(str(exc)) from exc
    return keys_dir() / f"{name}_ed25519"


def ensure_key(identity: str) -> tuple[Path, str, bool]:
    """Create the identity's keypair once; return (private path, public key, created)."""
    path = key_path(identity)
    public = Path(f"{path}.pub")
    if path.is_file() and public.is_file():
        return path, public.read_text(encoding="utf-8").strip(), False
    directory = keys_dir()
    directory.mkdir(parents=True, exist_ok=True)
    directory.chmod(0o700)
    ssh_keygen = shutil.which("ssh-keygen") or "ssh-keygen"
    subprocess.run(
        [
            ssh_keygen, "-q", "-t", "ed25519", "-N", "",
            "-C", f"nanobot-computer-{identity}", "-f", str(path),
        ],
        check=True,
        capture_output=True,
    )
    path.chmod(0o600)
    return path, public.read_text(encoding="utf-8").strip(), True


def normalize_public_key(text: str) -> str:
    """Keep 'type base64 [comment]', dropping any authorized_keys options in front."""
    parts = text.strip().split()
    for index, part in enumerate(parts):
        if part in KEY_TYPES or part.startswith(("ecdsa-sha2-", "sk-")):
            if index + 1 < len(parts):
                return " ".join(parts[index:])
    raise IdentityError(f"not an ssh public key: {text.strip()[:60]!r}")


def install_login_key(public_key: str) -> tuple[Path, bool]:
    """Authorize the key for a plain ssh login: the bot runs every tool itself."""
    key = normalize_public_key(public_key)
    blob = key.split()[1]
    path = authorized_keys_file()
    existing = path.read_text(encoding="utf-8") if path.exists() else ""
    if blob in existing:
        return path, False
    path.parent.mkdir(parents=True, exist_ok=True)
    path.parent.chmod(0o700)
    if existing and not existing.endswith("\n"):
        existing += "\n"
    path.write_text(existing + key + "\n", encoding="utf-8")
    path.chmod(0o600)
    return path, True


def authorized_keys_file() -> Path:
    return Path.home() / ".ssh" / "authorized_keys"


def install_authorized_key(
    command: str,
    public_key: str,
    *,
    forward_loopback: bool = False,
    open_loopback: bool = False,
) -> tuple[Path, bool]:
    """Pin ``command`` to the key in ~/.ssh/authorized_keys; return (path, added)."""
    key = normalize_public_key(public_key)
    blob = key.split()[1]
    path = authorized_keys_file()
    existing = path.read_text(encoding="utf-8") if path.exists() else ""
    if blob in existing:
        return path, False
    path.parent.mkdir(parents=True, exist_ok=True)
    path.parent.chmod(0o700)
    if existing and not existing.endswith("\n"):
        existing += "\n"
    entry = authorized_key_hint(
        command, key, forward_loopback=forward_loopback, open_loopback=open_loopback,
    )
    path.write_text(existing + entry + "\n", encoding="utf-8")
    path.chmod(0o600)
    return path, True
