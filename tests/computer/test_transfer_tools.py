from __future__ import annotations

import asyncio
from pathlib import Path
from typing import Any

from nanobot.agent.tools.computers import GetTool, PutTool
from nanobot.agent.tools.context import RequestContext, request_context
from nanobot.computer import state
from nanobot.computer.client import ComputerUnreachableError


class _Remote:
    notify_interval = 15.0

    def __init__(self, name: str) -> None:
        self.name = name
        self.received: dict[str, bytes] = {}
        self.sent: list[dict[str, Any]] = []

    async def put_file(self, source: Path, destination: str) -> int:
        payload = source.read_bytes()
        self.received[destination] = payload
        return len(payload)

    async def get_file(self, source: str, destination: Path) -> int:
        payload = self.received[source]
        destination.parent.mkdir(parents=True, exist_ok=True)
        destination.write_bytes(payload)
        return len(payload)


class _Registry:
    def __init__(self, targets: dict[str, Any]) -> None:
        self._targets = targets

    def get(self, name: str) -> Any:
        return self._targets.get(name)


class _Watcher:
    def __init__(self) -> None:
        self.watched: list[tuple[Any, str]] = []

    def watch(self, target: Any, *, channel: str, chat_id: str, session_key: str | None,
              interval: float) -> None:
        self.watched.append((target, channel))


def _ctx(session_key: str = "s1"):
    return request_context(
        RequestContext(channel="test", chat_id="1", session_key=session_key, workspace=Path("."))
    )


def test_put_and_get_move_bytes_to_the_active_computer(tmp_path: Path) -> None:
    remote = _Remote("box")
    registry = _Registry({"box": remote})
    put = PutTool(registry, tmp_path)
    get = GetTool(registry, tmp_path)
    source = tmp_path / "local.bin"
    source.write_bytes(b"payload")

    with _ctx("s1"):
        state.select("s1", "box")
        try:
            result = asyncio.run(put.execute(source=str(source), destination="drop/local.bin"))
            assert "7 bytes" in str(result)
            assert remote.received["drop/local.bin"] == b"payload"

            back = tmp_path / "back.bin"
            result = asyncio.run(get.execute(source="drop/local.bin", destination=str(back)))
            assert "7 bytes" in str(result)
            assert back.read_bytes() == b"payload"
        finally:
            state.clear("s1")


def test_local_put_and_get_copy_within_the_workspace(tmp_path: Path) -> None:
    registry = _Registry({})
    put = PutTool(registry, tmp_path)
    get = GetTool(registry, tmp_path)
    (tmp_path / "a.txt").write_text("hello", encoding="utf-8")

    asyncio.run(put.execute(source="a.txt", destination="nested/b.txt"))
    assert (tmp_path / "nested" / "b.txt").read_text(encoding="utf-8") == "hello"

    asyncio.run(get.execute(source="nested/b.txt", destination="c.txt"))
    assert (tmp_path / "c.txt").read_text(encoding="utf-8") == "hello"


def test_put_reports_a_missing_source(tmp_path: Path) -> None:
    put = PutTool(_Registry({}), tmp_path)

    result = asyncio.run(put.execute(source="absent.bin", destination="x.bin"))

    assert "not a file" in str(result)


def test_put_falls_back_to_local_when_the_computer_is_unreachable(tmp_path: Path) -> None:
    class _Dead(_Remote):
        async def put_file(self, source: Path, destination: str) -> int:
            raise ComputerUnreachableError("box: ConnectionRefusedError")

    watcher = _Watcher()
    registry = _Registry({"box": _Dead("box")})
    put = PutTool(registry, tmp_path, watcher=watcher)
    (tmp_path / "a.bin").write_bytes(b"x")

    with _ctx("s2"):
        state.select("s2", "box")
        try:
            result = asyncio.run(put.execute(source="a.bin", destination="b.bin"))
            assert "computer changed to local" in str(result)
            assert state.active("s2") == "local"
            assert watcher.watched and watcher.watched[0][0].name == "box"
        finally:
            state.clear("s2")
