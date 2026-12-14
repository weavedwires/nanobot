"""The rename_session tool renames the saved WebUI chat it runs in."""

from __future__ import annotations

from typing import Any
from unittest.mock import AsyncMock, MagicMock

import pytest

from nanobot.agent.tools.context import RequestContext, request_context
from nanobot.agent.tools.session_title import RenameSessionTool, normalize_title
from nanobot.bus.queue import MessageBus
from nanobot.channels.base import BaseChannel
from nanobot.session.manager import SessionManager


def test_normalize_title_keeps_one_line_and_bounds() -> None:
    assert normalize_title("  Планировщик   1С  ") == "Планировщик 1С"
    assert normalize_title("") is None
    assert normalize_title("a\nb") is None  # a newline is a control character
    assert normalize_title("x" * 61) is None
    assert normalize_title("bad\u202eorder") is None
    assert normalize_title(42) is None


@pytest.mark.asyncio
async def test_rename_writes_the_previous_title_only_once(tmp_path: Any) -> None:
    sessions = MagicMock(spec=SessionManager)
    sessions.state.mutate_metadata = AsyncMock(side_effect=[(True, {}), (False, {})])
    bus = MagicMock(spec=MessageBus)
    bus.publish_outbound = AsyncMock()
    tool = RenameSessionTool(sessions, bus)

    with request_context(RequestContext(
        channel="websocket", chat_id="chat-1", session_key="websocket:chat-1",
        session_generation="g1",
    )):
        assert await tool.execute(title="Новый UI") == "Title updated."
        assert await tool.execute(title="Новый UI") == "Title unchanged."

    change = sessions.state.mutate_metadata.await_args_list[0].args[1]
    metadata: dict[str, Any] = {}
    assert change(metadata) is True and metadata["title"] == "Новый UI"
    assert change(metadata) is False


@pytest.mark.asyncio
async def test_rename_works_in_any_channel_and_lets_the_adapter_take_the_title() -> None:
    sessions = MagicMock(spec=SessionManager)
    sessions.state.mutate_metadata = AsyncMock(return_value=(True, {}))
    channel = MagicMock()
    channel.apply_session_title = AsyncMock(return_value=None)
    manager = MagicMock()
    manager.get_channel.return_value = channel
    bus = MagicMock(spec=MessageBus)
    bus.channel_manager = manager
    bus.publish_outbound = AsyncMock()
    tool = RenameSessionTool(sessions, bus)

    with request_context(RequestContext(
        channel="telegram", chat_id="-1001", session_key="telegram:-1001:topic:7",
        session_generation="g1",
    )):
        assert await tool.execute(title="Расписание") == "Title updated."

    bus.publish_outbound.assert_not_awaited()
    channel.apply_session_title.assert_awaited_once_with(
        chat_id="-1001", session_key="telegram:-1001:topic:7", title="Расписание",
        metadata={},
    )


@pytest.mark.asyncio
async def test_rename_reports_a_channel_that_could_not_take_the_title() -> None:
    sessions = MagicMock(spec=SessionManager)
    sessions.state.mutate_metadata = AsyncMock(return_value=(True, {}))
    channel = MagicMock()
    channel.apply_session_title = AsyncMock(
        return_value="Telegram private chats have no title to rename",
    )
    manager = MagicMock()
    manager.get_channel.return_value = channel
    bus = MagicMock(spec=MessageBus)
    bus.channel_manager = manager
    tool = RenameSessionTool(sessions, bus)

    with request_context(RequestContext(
        channel="telegram", chat_id="42", session_key="telegram:42",
        session_generation="g1",
    )):
        result = await tool.execute(title="Личный чат")

    assert result == "Title updated. Telegram private chats have no title to rename"


@pytest.mark.asyncio
async def test_a_channel_without_a_visible_name_drops_the_title() -> None:
    class _PlainChannel(BaseChannel):
        async def start(self) -> None:
            pass

        async def stop(self) -> None:
            pass

        async def send(self, msg: Any) -> None:
            pass

    channel = _PlainChannel(MagicMock(), MagicMock(spec=MessageBus))
    note = await channel.apply_session_title(
        chat_id="1", session_key="cli:1", title="x", metadata={},
    )

    assert note is None
