"""The set of computers the agent knows about, built from tools.computers."""

from __future__ import annotations

from nanobot.computer.client import ComputerUnreachableError, RemoteComputer
from nanobot.computer.state import LOCAL
from nanobot.config.schema import ToolsConfig


class ComputerRegistry:
    """Name -> remote computer mapping for one agent configuration."""

    def __init__(self, targets: dict[str, RemoteComputer]) -> None:
        self._targets = dict(targets)

    @classmethod
    def from_tools_config(cls, config: ToolsConfig) -> ComputerRegistry:
        targets = {
            name: RemoteComputer.from_config(name, target)
            for name, target in (config.computers or {}).items()
        }
        return cls(targets)

    def __bool__(self) -> bool:
        return bool(self._targets)

    def names(self) -> list[str]:
        return [LOCAL, *sorted(self._targets)]

    def get(self, name: str) -> RemoteComputer | None:
        return self._targets.get(name)

    def is_remote(self, name: str) -> bool:
        return name != LOCAL and name in self._targets

    async def require_reachable(self, name: str) -> RemoteComputer:
        target = self._targets.get(name)
        if target is None:
            raise ComputerUnreachableError(f"unknown computer: {name} (known: {', '.join(self.names())})")
        await target.check()
        return target
