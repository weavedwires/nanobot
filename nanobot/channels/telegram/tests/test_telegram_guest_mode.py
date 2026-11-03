"""Guest mode, ``<n>`` history prefix and live progress folding."""

import time
from types import SimpleNamespace
from unittest.mock import AsyncMock

import pytest

try:
    import telegram  # noqa: F401
except ImportError:
    pytest.skip("Telegram dependencies not installed (python-telegram-bot)", allow_module_level=True)

from nanobot.bus.events import OutboundMessage
from nanobot.bus.outbound_events import ProgressEvent
from nanobot.bus.queue import MessageBus
from nanobot.channels.telegram.runtime import (
    TelegramChannel,
    _GuestMessageHandler,
    _StreamBuf,
)


class _Bot:
    def __init__(self) -> None:
        self.sent: list[dict] = []
        self.edits: list[dict] = []
        self.guest_answers: list[dict] = []

    async def send_message(self, **kwargs):
        self.sent.append(kwargs)
        return SimpleNamespace(message_id=len(self.sent))

    async def edit_message_text(self, **kwargs):
        self.edits.append(kwargs)
        return SimpleNamespace(message_id=1)

    async def answer_guest_query(self, *, guest_query_id, result):
        self.guest_answers.append({"guest_query_id": guest_query_id, "result": result})
        return SimpleNamespace(inline_message_id="im-1")

    async def send_chat_action(self, **_kwargs):
        pass


def _channel(*, allow_from: list[str] | None = None, guest_mode: bool = True) -> TelegramChannel:
    config = {
        "enabled": True,
        "token": "123:abc",
        "allow_from": allow_from if allow_from is not None else ["alice"],
        "guest_mode": guest_mode,
        "chat_history_limit": 20,
        "streaming": True,
        "stream_edit_interval": 0.1,
    }
    channel = TelegramChannel(config, MessageBus())
    channel._bot_username = "nanobot_test"
    channel._bot_user_id = 999
    channel._app = SimpleNamespace(bot=_Bot())
    channel._app_ready.set()
    return channel


def _group_message(text: str, *, chat_id: int = -100123, username: str = "bob", user_id: int = 7):
    return SimpleNamespace(
        chat=SimpleNamespace(type="group", id=chat_id),
        chat_id=chat_id,
        text=text,
        caption=None,
        message_id=10,
        reply_to_message=None,
    ), SimpleNamespace(id=user_id, username=username, first_name="Bob")


def _guest_summon(
    text: str,
    *,
    chat_id: int = -100555,
    caller_username: str = "alice",
    caller_id: int = 12345,
):
    return SimpleNamespace(
        chat=SimpleNamespace(type="group", id=chat_id),
        chat_id=chat_id,
        text=text,
        caption=None,
        message_id=42,
        message_thread_id=None,
        reply_to_message=None,
        guest_query_id="gq-1",
        guest_bot_caller_user=SimpleNamespace(
            id=caller_id, username=caller_username, first_name="Alice",
        ),
        guest_bot_caller_chat=SimpleNamespace(id=chat_id),
    )


def test_split_history_prefix() -> None:
    assert TelegramChannel._split_history_prefix("5 о чём говорили") == (5, "о чём говорили")
    assert TelegramChannel._split_history_prefix("1000 о чём говорили") == (1000, "о чём говорили")
    assert TelegramChannel._split_history_prefix("какая погода") == (0, "какая погода")
    assert TelegramChannel._split_history_prefix("  12  ") == (12, "")


def test_history_buffer_keeps_a_thousand_messages() -> None:
    channel = _channel()

    for index in range(1200):
        channel._buffer_chat_message(*_group_message(f"m{index}"))

    assert channel._history_capacity() >= 1000
    assert len(channel._chat_history["-100123"]) == 1000
    assert channel._chat_history["-100123"][0][1] == "m200"
    assert channel._chat_history["-100123"][-1][1] == "m1199"

    history = channel._format_chat_history("-100123", 1000)
    assert history is not None
    assert "m1199" in history
    assert "m200" not in history or "опущено" in history
    assert len(history) <= int(channel.config.chat_history_max_chars) + 200


def test_history_request_is_capped_by_budget() -> None:
    config = {
        "enabled": True,
        "token": "123:abc",
        "allow_from": ["alice"],
        "chat_history_max_chars": 1000,
        "chat_history_limit": 1000,
    }
    channel = TelegramChannel(config, MessageBus())

    for index in range(50):
        channel._buffer_chat_message(*_group_message(f"сообщение номер {index} с текстом"))

    history = channel._format_chat_history("-100123", 50)

    assert history is not None
    assert "опущено" in history
    assert "сообщение номер 49" in history
    assert len(history) <= 1200


def test_strip_bot_mention() -> None:
    channel = _channel()

    assert channel._strip_bot_mention("@nanobot_test 3 о чём говорили") == "3 о чём говорили"
    assert channel._strip_bot_mention("привет @nanobot_test") == "привет"
    assert channel._strip_bot_mention("@nanobot_tests counted") == "@nanobot_tests counted"


def test_chat_history_is_group_only_and_bounded() -> None:
    channel = _channel()
    message, user = _group_message("первое")
    channel._buffer_chat_message(message, user)

    private_message = SimpleNamespace(
        chat=SimpleNamespace(type="private", id=1), chat_id=1, text="личное", caption=None,
    )
    channel._buffer_chat_message(private_message, user)

    assert "-100123" in channel._chat_history
    assert "1" not in channel._chat_history

    for index in range(60):
        channel._buffer_chat_message(*_group_message(f"m{index}"))
    assert len(channel._chat_history["-100123"]) <= channel._history_capacity()

    history = channel._format_chat_history("-100123", 2)
    assert history is not None
    assert history.count("\n") >= 2
    assert "m59" in history
    assert channel._format_chat_history("-100123", 0) is None


def test_guest_handler_only_matches_guest_updates() -> None:
    handler = _GuestMessageHandler(AsyncMock())
    guest_update = SimpleNamespace(guest_message=object())
    plain_update = SimpleNamespace(guest_message=None)

    # Non-Update objects are never claimed.
    assert handler.check_update(guest_update) is False
    assert handler.check_update(plain_update) is False


@pytest.mark.asyncio
async def test_unpaired_guest_summon_is_ignored_silently() -> None:
    channel = _channel(allow_from=["alice"])
    channel._handle_message = AsyncMock()
    message = _guest_summon("@nanobot_test привет", caller_username="stranger")

    await channel._process_guest_message(message)

    channel._handle_message.assert_not_called()
    assert channel._pending_guest == {}
    assert channel._app.bot.guest_answers == []


@pytest.mark.asyncio
async def test_paired_guest_summon_attaches_history_and_marks_pending() -> None:
    channel = _channel(allow_from=["alice"])
    channel._handle_message = AsyncMock()
    channel._buffer_chat_message(*_group_message("обсуждали мосты", chat_id=-100555, username="bob"))
    channel._buffer_chat_message(*_group_message("и туннели", chat_id=-100555, username="eve"))

    await channel._process_guest_message(_guest_summon("@nanobot_test 2 о чём говорили"))

    channel._handle_message.assert_awaited_once()
    kwargs = channel._handle_message.await_args.kwargs
    assert "обсуждали мосты" in kwargs["content"]
    assert "и туннели" in kwargs["content"]
    assert "о чём говорили" in kwargs["content"]
    assert kwargs["metadata"]["guest"] is True
    assert kwargs["is_dm"] is False
    assert channel._pending_guest["-100555"][0] == "gq-1"


@pytest.mark.asyncio
async def test_guest_final_answer_uses_answer_guest_query() -> None:
    channel = _channel()
    channel._pending_guest["-100555"] = ("gq-1", time.monotonic() + 60)

    await channel.send(
        OutboundMessage(channel="telegram", chat_id="-100555", content="сейчас +5", metadata={})
    )

    bot = channel._app.bot
    assert bot.sent == []
    assert bot.guest_answers[0]["guest_query_id"] == "gq-1"
    assert bot.guest_answers[0]["result"].input_message_content.message_text == "сейчас +5"
    assert channel._pending_guest == {}


@pytest.mark.asyncio
async def test_live_progress_reuses_one_message() -> None:
    channel = _channel()
    metadata = {"_wants_stream": True}
    first = OutboundMessage(
        channel="telegram", chat_id="-100123", content="Смотрю погоду",
        metadata=dict(metadata),
        event=ProgressEvent(content="Смотрю погоду", tool_hint=True),
    )
    second_msg = OutboundMessage(
        channel="telegram", chat_id="-100123", content="Считаю ветер",
        metadata=dict(metadata),
        event=ProgressEvent(content="Считаю ветер", tool_hint=True),
    )

    assert await channel._maybe_render_live_progress(first) is True
    bot = channel._app.bot
    assert len(bot.sent) == 1

    channel._stream_bufs["-100123"].last_edit = 0.0
    assert await channel._maybe_render_live_progress(second_msg) is True
    assert len(bot.sent) == 1
    assert len(bot.edits) == 1
    assert "Смотрю погоду" in bot.edits[0]["text"]
    assert "Считаю ветер" in bot.edits[0]["text"]


@pytest.mark.asyncio
async def test_stream_end_replaces_progress_with_final_answer() -> None:
    channel = _channel()
    buf = _StreamBuf(text="Ответ", message_id=5, progress=["Смотрю погоду"])
    channel._stream_bufs["-100123"] = buf

    await channel.send_delta("-100123", "", {"_wants_stream": True}, stream_end=True)

    bot = channel._app.bot
    assert bot.edits[-1]["text"] == "Ответ"
    assert "-100123" not in channel._stream_bufs
