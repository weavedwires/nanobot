"""Non-loopback, non-container addresses assigned to this machine."""

from __future__ import annotations

import ipaddress
import re
import socket
import subprocess
from dataclasses import dataclass

_CONTAINER_PREFIXES = ("docker", "br-", "veth", "virbr", "podman", "cni", "flannel", "kube")
_ADDR_LINE = re.compile(
    r"^\d+:\s+([^@\s:]+)(?:@\S+)?\s+inet6?\s+([^\s/]+)/\d+\s+.*\bscope\s+(\S+)"
)


@dataclass(frozen=True)
class LocalAddress:
    interface: str
    address: str

    @property
    def is_ipv6(self) -> bool:
        return ipaddress.ip_address(self.address).version == 6

    def with_port(self, port: int) -> str:
        host = f"[{self.address}]" if self.is_ipv6 else self.address
        return f"{host}:{port}"


def _is_local(address: str) -> bool:
    parsed = ipaddress.ip_address(address)
    return parsed.is_loopback or parsed.is_link_local


def parse_ip_addresses(text: str) -> list[LocalAddress]:
    """Read `ip -o addr show` output: global-scope addresses outside containers."""
    found: list[LocalAddress] = []
    seen: set[str] = set()
    for line in text.splitlines():
        match = _ADDR_LINE.match(line.strip())
        if match is None:
            continue
        interface, address, scope = match.groups()
        if scope != "global" or address in seen:
            continue
        if interface.startswith(_CONTAINER_PREFIXES) or _is_local(address):
            continue
        seen.add(address)
        found.append(LocalAddress(interface=interface, address=address))
    return found


def _from_hostname() -> list[LocalAddress]:
    try:
        infos = socket.getaddrinfo(socket.gethostname(), None)
    except OSError:
        return []
    found: list[LocalAddress] = []
    seen: set[str] = set()
    for info in infos:
        address = info[4][0]
        if not address or address in seen:
            continue
        try:
            if _is_local(address):
                continue
        except ValueError:
            continue
        seen.add(address)
        found.append(LocalAddress(interface="", address=address))
    return found


def local_addresses() -> list[LocalAddress]:
    """Addresses the machine actually has, best-effort across platforms."""
    try:
        result = subprocess.run(
            ["ip", "-o", "addr", "show"], capture_output=True, text=True, timeout=5, check=False,
        )
    except (OSError, subprocess.SubprocessError):
        result = None
    if result is not None and result.returncode == 0:
        addresses = parse_ip_addresses(result.stdout)
        if addresses:
            return addresses
    return _from_hostname()
