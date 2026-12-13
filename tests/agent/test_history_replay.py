from __future__ import annotations

import json
from datetime import datetime
from datetime import timezone as dt_timezone
from pathlib import Path
from types import SimpleNamespace
from typing import cast
from unittest.mock import AsyncMock, MagicMock
from zoneinfo import ZoneInfo

import pytest

from agent.session_helpers import make_agent_loop
from nanobot.agent.loop import AgentLoop, TurnContext, TurnKind
from nanobot.bus.events import InboundMessage
from nanobot.bus.queue import MessageBus
from nanobot.providers.base import LLMResponse
from nanobot.session.manager import Session
from nanobot.session.replay_time import annotate_user_message_times


def _make_loop(tmp_path: Path, context_window_tokens: int = 200_000) -> AgentLoop:
    provider = MagicMock()
    provider.get_default_model.return_value = "test-model"
    provider.generation.max_tokens = 4096
    return make_agent_loop(
        bus=MessageBus(),
        provider=provider,
        workspace=tmp_path,
        model="test-model",
        context_window_tokens=context_window_tokens,
        message_time_stamps=True,
    )


def _populated_session(turns: int) -> Session:
    session = Session(key="test:populated")
    for index in range(turns):
        session.add_message("user", f"msg-{index}")
        session.add_message("assistant", f"reply-{index}")
    return session


def _tool_round(call_id: str) -> list[dict]:
    return [
        {
            "role": "assistant",
            "content": None,
            "tool_calls": [
                {"id": call_id, "type": "function", "function": {"name": "x", "arguments": "{}"}}
            ],
        },
        {"role": "tool", "tool_call_id": call_id, "name": "x", "content": "ok"},
    ]


def test_default_history_has_no_message_count_limit() -> None:
    session = _populated_session(1_001)

    history = session.get_history()

    assert len(history) == 2_002
    assert history[0]["content"] == "msg-0"
    assert history[-1]["content"] == "reply-1000"


def test_explicit_message_limit_still_starts_at_user_turn() -> None:
    history = _populated_session(30).get_history(max_messages=25)

    assert len(history) <= 25
    assert history[0]["role"] == "user"


@pytest.mark.asyncio
async def test_process_message_hands_complete_replay_to_runner(tmp_path: Path) -> None:
    loop = _make_loop(tmp_path, context_window_tokens=32_768)
    loop.provider.chat_stream_with_retry = AsyncMock(
        return_value=LLMResponse(content="ok", tool_calls=[], usage=None)
    )
    loop.tools.get_definitions = MagicMock(return_value=[])

    session = await loop.sessions.state.import_messages("cli:test", _populated_session(30).messages)
    expected_history = loop._replay_history(session, is_subagent=False)
    loop.provider.aclose = AsyncMock()
    result = await loop.process_direct("hello", session_key="cli:test")

    assert result is not None
    sent = loop.provider.chat_stream_with_retry.await_args.kwargs["messages"]
    assert sent[1:-1] == expected_history
    # The fresh turn carries the same replay prefix as its history counterparts.
    assert sent[-1]["content"].startswith("[Message Time: ")
    assert "hello" in sent[-1]["content"]
    await loop.aclose()


@pytest.mark.asyncio
async def test_runner_checkpoint_keeps_current_user_as_replay_boundary(tmp_path: Path) -> None:
    loop = _make_loop(tmp_path, context_window_tokens=8_000)
    loop.provider.estimate_prompt_tokens.side_effect = (
        lambda messages, tools, model: (100 * len(messages), "test")
    )
    loop.provider.chat_stream_with_retry = AsyncMock(
        return_value=LLMResponse(content="ok", tool_calls=[], usage=None)
    )
    loop.tools.get_definitions = MagicMock(return_value=[])

    session = loop.sessions.get_or_create("cli:test")
    session.add_message("user", "old")
    session.add_message("assistant", "old answer")
    session.add_message("user", "long older turn")
    for index in range(70):
        session.messages.extend(_tool_round(f"older-{index}"))
    session.add_message("assistant", "older final")

    result = await loop._process_message(
        InboundMessage(
            channel="cli",
            sender_id="user",
            chat_id="test",
            content="new question",
        )
    )

    assert result is not None
    sent_messages = loop.provider.chat_stream_with_retry.await_args.kwargs["messages"]
    sent_text = "\n".join(str(message.get("content")) for message in sent_messages)
    assert "new question" in sent_text
    assert [message["role"] for message in sent_messages] == ["system", "user"]
    assert sent_messages[1]["content"].startswith("[Message Time: ")
    assert "new question\n\n" in sent_messages[1]["content"]
    assert f"Current project (JSON path): {json.dumps(str(tmp_path.resolve()), ensure_ascii=False)}" in sent_messages[1]["content"]
    assert any(message.get("content") == "long older turn" for message in session.messages)


def _local_prefix(timestamp: str, zone: str = "Asia/Yekaterinburg") -> str:
    return "[Message Time: " + (
        datetime.fromisoformat(timestamp).astimezone(ZoneInfo(zone)).strftime("%Y-%m-%d %H:%M")
    ) + "]\n"


def test_replay_history_annotates_user_turns_only(tmp_path: Path) -> None:
    loop = _make_loop(tmp_path)
    loop.context.timezone = "Asia/Yekaterinburg"
    session = Session(key="test:replay-annotate")
    session.add_message("user", "старое")
    session.add_message("assistant", "ответ")
    session.add_message("user", "свежее")

    history = loop._replay_history(session, is_subagent=False)

    assert [message["role"] for message in history] == ["user", "assistant", "user"]
    assert history[0]["content"] == _local_prefix(session.messages[0]["timestamp"]) + "старое"
    assert history[1]["content"] == "ответ"
    assert history[2]["content"] == _local_prefix(session.messages[2]["timestamp"]) + "свежее"
    # The timestamp is folded into the text, never leaked as a provider key.
    assert all("timestamp" not in message for message in history)


def test_current_turn_time_uses_the_same_zone_as_replayed_history(tmp_path: Path) -> None:
    """The fresh turn must carry the same prefix the same message gets in replay."""
    loop = _make_loop(tmp_path)
    loop.context.timezone = "Asia/Yekaterinburg"
    session = Session(key="test:current-turn-zone")
    session.add_message("user", "старое")
    session.add_message("assistant", "ответ")
    session.add_message("user", "свежее")
    replayed = annotate_user_message_times(
        [{"role": "user", "content": "свежее", "timestamp": session.messages[-1]["timestamp"]}],
        "Asia/Yekaterinburg",
    )[0]["content"]

    ctx = SimpleNamespace(
        msg=SimpleNamespace(
            content="свежее",
            timestamp=datetime.fromisoformat(session.messages[-1]["timestamp"]),
        ),
        kind=TurnKind.USER,
        input_persisted_early=True,
        session=session,
    )

    annotated = loop._annotated_current_message(cast(TurnContext, ctx))

    local_prefix = _local_prefix(session.messages[-1]["timestamp"])
    utc_prefix = "[Message Time: " + (
        datetime.fromisoformat(session.messages[-1]["timestamp"])
        .astimezone(dt_timezone.utc)
        .strftime("%Y-%m-%d %H:%M")
    ) + "]\n"

    assert local_prefix != utc_prefix  # the fixture is only meaningful off-UTC
    assert annotated == replayed
    assert annotated.startswith(local_prefix)
    assert not annotated.startswith(utc_prefix)


def test_inbound_message_is_aware_utc() -> None:
    """A naive inbound timestamp would be re-rendered five hours off in MSK+2."""
    msg = InboundMessage(channel="cli", sender_id="user", chat_id="c", content="hi")

    assert msg.timestamp.tzinfo is not None
    assert abs((datetime.now(dt_timezone.utc) - msg.timestamp).total_seconds()) < 5
