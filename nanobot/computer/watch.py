"""Tell the chat again when a computer that failed comes back online."""

from __future__ import annotations

import asyncio
import time
from dataclasses import dataclass, field
from typing import Any

from nanobot.computer.client import ComputerUnreachableError, RemoteComputer


@dataclass
class _Watch:
    computer: RemoteComputer
    channel: str
    chat_id: str
    session_key: str | None
    interval: float = 15.0
    next_check: float = field(default_factory=time.monotonic)


class ReachabilityWatcher:
    """Poll one machine after a failed call and report when it answers again."""

    def __init__(self, bus: Any) -> None:
        self._bus = bus
        self._watches: dict[str, _Watch] = {}
        self._task: asyncio.Task[None] | None = None

    @property
    def watched(self) -> set[str]:
        return set(self._watches)

    def watch(self, computer: RemoteComputer, *, channel: str, chat_id: str,
              session_key: str | None, interval: float) -> None:
        if not (channel and chat_id) or self._bus is None:
            return
        entry = self._watches.get(computer.name)
        if entry is None:
            entry = _Watch(
                computer=computer,
                channel=channel,
                chat_id=chat_id,
                session_key=session_key,
                interval=max(1.0, float(interval or 15.0)),
                next_check=time.monotonic() + max(1.0, float(interval or 15.0)),
            )
            self._watches[computer.name] = entry
        else:
            entry.channel = channel
            entry.chat_id = chat_id
            entry.session_key = session_key
        self._ensure_task()

    def forget(self, name: str) -> None:
        self._watches.pop(name, None)

    def _ensure_task(self) -> None:
        if self._task is not None and not self._task.done():
            return
        try:
            loop = asyncio.get_running_loop()
        except RuntimeError:
            return
        self._task = loop.create_task(self._run(), name="computer-reachability-watch")

    async def _run(self) -> None:
        while True:
            await asyncio.sleep(1.0)
            now = time.monotonic()
            for name, entry in list(self._watches.items()):
                if now < entry.next_check:
                    continue
                entry.next_check = now + entry.interval
                try:
                    await entry.computer.check()
                except ComputerUnreachableError:
                    continue
                except Exception:  # noqa: BLE001 - a watcher must never take the loop down
                    continue
                self._watches.pop(name, None)
                await self._notify(entry)

    async def _notify(self, entry: _Watch) -> None:
        from nanobot.bus.events import OutboundMessage

        if self._bus is None:
            return
        try:
            await self._bus.publish_outbound(
                OutboundMessage(
                    channel=entry.channel,
                    chat_id=entry.chat_id,
                    content=f"Компьютер {entry.computer.name} снова в сети.",
                )
            )
        except Exception:  # noqa: BLE001 - delivery problems must not stop the watcher
            pass
