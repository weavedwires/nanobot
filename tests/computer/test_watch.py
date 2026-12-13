from __future__ import annotations

import asyncio
from typing import Any

from nanobot.computer.client import ComputerUnreachableError
from nanobot.computer.watch import ReachabilityWatcher


class _Bus:
    def __init__(self) -> None:
        self.sent: list[Any] = []

    async def publish_outbound(self, message: Any) -> None:
        self.sent.append(message)


class _Flaky:
    """Unreachable at first, then healthy."""

    def __init__(self, name: str = "box", fail_times: int = 1) -> None:
        self.name = name
        self.notify_interval = 1.0
        self._fail_times = fail_times
        self.checks = 0

    async def check(self) -> None:
        self.checks += 1
        if self.checks <= self._fail_times:
            raise ComputerUnreachableError(f"{self.name}: down")


def test_watcher_reports_when_the_machine_comes_back() -> None:
    async def scenario() -> tuple[int, list[Any]]:
        bus = _Bus()
        watcher = ReachabilityWatcher(bus)
        computer = _Flaky()
        watcher.watch(computer, channel="websocket", chat_id="c1", session_key="s1", interval=1.0)
        for _ in range(80):
            await asyncio.sleep(0.1)
            if bus.sent:
                break
        return computer.checks, bus.sent

    checks, sent = asyncio.run(scenario())

    assert checks >= 2
    assert len(sent) == 1
    assert "снова в сети" in sent[0].content
    assert sent[0].chat_id == "c1"


def test_watcher_keeps_quiet_while_the_machine_stays_down() -> None:
    async def scenario() -> tuple[int, list[Any]]:
        bus = _Bus()
        watcher = ReachabilityWatcher(bus)
        computer = _Flaky(fail_times=10)
        watcher.watch(computer, channel="websocket", chat_id="c1", session_key="s1", interval=1.0)
        await asyncio.sleep(2.5)
        return computer.checks, bus.sent

    checks, sent = asyncio.run(scenario())

    assert checks >= 2
    assert sent == []


def test_watcher_ignores_machines_without_a_chat() -> None:
    bus = _Bus()
    watcher = ReachabilityWatcher(bus)
    watcher.watch(_Flaky(), channel="", chat_id="", session_key=None, interval=1.0)

    assert watcher.watched == set()
