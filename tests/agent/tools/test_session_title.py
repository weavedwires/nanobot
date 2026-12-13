"""The rename_session tool renames the saved WebUI chat it runs in."""

from __future__ import annotations

from typing import Any
from unittest.mock import AsyncMock, MagicMock

import pytest

from nanobot.agent.tools.context import RequestContext, request_context
from nanobot.agent.tools.session_title import RenameSessionTool, normalize_title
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
    bus = MagicMock()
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
async def test_rename_refuses_outside_a_saved_webui_chat() -> None:
    tool = RenameSessionTool(MagicMock(spec=SessionManager), None)

    with request_context(RequestContext(channel="telegram", chat_id="1")):
        result = await tool.execute(title="x")

    assert getattr(result, "is_error", False) or "only available" in str(result)
