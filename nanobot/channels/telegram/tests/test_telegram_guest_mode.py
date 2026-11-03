"""Guest mode, ``<n>`` history prefix and live progress folding."""

import time
from datetime import datetime, timezone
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
from nanobot.channels.telegram.history_store import TelegramHistoryStore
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
        return SimpleNamespace(message_id=100 + len(self.sent))

    async def edit_message_text(self, **kwargs):
        self.edits.append(kwargs)
        return SimpleNamespace(message_id=1)

    async def answer_guest_query(self, *, guest_query_id, result):
        self.guest_answers.append({"guest_query_id": guest_query_id, "result": result})
        return SimpleNamespace(inline_message_id="im-1")

    async def send_chat_action(self, **_kwargs):
        pass


def _channel(db_path=None, **overrides) -> TelegramChannel:
    config = {
        "enabled": True,
        "token": "123:abc",
        "allow_from": ["alice"],
        "guest_mode": True,
        "chat_history_limit": 1000,
        "streaming": True,
        "stream_edit_interval": 0.1,
    }
    config.update(overrides)
    if db_path is not None:
        config["history_db"] = str(db_path)
    channel = TelegramChannel(config, MessageBus())
    channel._bot_username = "nanobot_test"
    channel._bot_user_id = 999
    channel._app = SimpleNamespace(bot=_Bot())
    channel._app_ready.set()
    return channel


def _group_message(
    text: str,
    *,
    chat_id: int = -100123,
    username: str = "bob",
    user_id: int = 7,
    message_id: int = 10,
):
    return (
        SimpleNamespace(
            chat=SimpleNamespace(type="group", id=chat_id),
            chat_id=chat_id,
            text=text,
            caption=None,
            message_id=message_id,
            reply_to_message=None,
        ),
        SimpleNamespace(id=user_id, username=username, first_name="Bob"),
    )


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


def test_strip_bot_mention() -> None:
    channel = _channel()

    assert channel._strip_bot_mention("@nanobot_test 3 о чём говорили") == "3 о чём говорили"
    assert channel._strip_bot_mention("привет @nanobot_test") == "привет"
    assert channel._strip_bot_mention("@nanobot_tests counted") == "@nanobot_tests counted"


def test_store_persists_across_instances(tmp_path) -> None:
    db = tmp_path / "history.sqlite3"
    first = TelegramHistoryStore(db)
    first.record(chat_id=-100, message_id=1, text="привет", sender="@bob")

    second = TelegramHistoryStore(db)

    assert second.recent(-100, 10) == [("@bob", "привет")]
    assert second.stats()["messages"] == 1


def test_store_keeps_unlimited_history_and_updates_in_place(tmp_path) -> None:
    store = TelegramHistoryStore(tmp_path / "history.sqlite3")
    for index in range(1200):
        store.record(chat_id=-100, message_id=index, text=f"m{index}")

    assert store.stats()["messages"] == 1200

    store.record(chat_id=-100, message_id=1200, text="черновик")
    store.update_text(chat_id=-100, message_id=1200, text="финал")

    assert store.recent(-100, 1)[0][1] == "финал"
    assert store.recent(-100, 2)[0][1] == "m1199"


def test_history_store_accepts_telegram_datetime(tmp_path) -> None:
    """PTB hands us ``message.date`` as datetime, never an epoch int."""
    channel = _channel(tmp_path / "history.sqlite3")
    message = SimpleNamespace(
        chat=SimpleNamespace(type="group", id=-5338396398),
        chat_id=-5338396398,
        text="тест",
        caption=None,
        message_id=7,
        date=datetime(2026, 11, 4, 2, 53, 59, tzinfo=timezone.utc),
        reply_to_message=None,
    )

    channel._buffer_chat_message(
        message, SimpleNamespace(id=12345, username="alice", first_name="Alice"),
    )

    rows = channel._history.recent(-5338396398, 1)
    assert rows == [("@alice", "тест")]


def test_chat_history_is_group_only(tmp_path) -> None:
    channel = _channel(tmp_path / "history.sqlite3")
    channel._buffer_chat_message(*_group_message("первое"))

    private_message = SimpleNamespace(
        chat=SimpleNamespace(type="private", id=1),
        chat_id=1,
        text="личное",
        caption=None,
        message_id=1,
    )
    channel._buffer_chat_message(
        private_message, SimpleNamespace(id=5, username="alice", first_name="Alice"),
    )

    assert channel._history.recent(-100123, 10) == [("@bob", "первое")]
    assert channel._history.recent(1, 10) == []
    assert channel._format_chat_history("1", 10) is None


def test_thousand_message_request_is_not_truncated(tmp_path) -> None:
    channel = _channel(tmp_path / "history.sqlite3")
    for index in range(1200):
        channel._buffer_chat_message(*_group_message(f"m{index}", message_id=index))

    history = channel._format_chat_history("-100123", 1000)

    assert history is not None
    assert "m1199" in history
    assert "m200" in history
    assert "m199" not in history
    assert "опущено" not in history


def test_history_request_is_capped_by_limit(tmp_path) -> None:
    channel = _channel(tmp_path / "history.sqlite3", chat_history_limit=5)
    for index in range(50):
        channel._buffer_chat_message(*_group_message(f"m{index}", message_id=index))

    history = channel._format_chat_history("-100123", 50)

    assert history is not None
    assert history.count("\n") == 5
    assert "m49" in history
    assert "m44" not in history


def test_guest_handler_only_matches_guest_updates() -> None:
    handler = _GuestMessageHandler(AsyncMock())

    # Non-Update objects are never claimed.
    assert handler.check_update(SimpleNamespace(guest_message=object())) is False
    assert handler.check_update(SimpleNamespace(guest_message=None)) is False


@pytest.mark.asyncio
async def test_unpaired_guest_summon_is_ignored_silently(tmp_path) -> None:
    channel = _channel(tmp_path / "history.sqlite3", allow_from=["alice"])
    channel._handle_message = AsyncMock()

    await channel._process_guest_message(_guest_summon("@nanobot_test привет", caller_username="x"))

    channel._handle_message.assert_not_called()
    assert channel._pending_guest == {}
    assert channel._app.bot.guest_answers == []


@pytest.mark.asyncio
async def test_paired_guest_summon_attaches_history_and_marks_pending(tmp_path) -> None:
    channel = _channel(tmp_path / "history.sqlite3")
    channel._handle_message = AsyncMock()
    channel._buffer_chat_message(
        *_group_message("обсуждали мосты", chat_id=-100555, username="bob", message_id=1),
    )
    channel._buffer_chat_message(
        *_group_message("и туннели", chat_id=-100555, username="eve", message_id=2),
    )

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
async def test_bot_reply_is_stored_in_history(tmp_path) -> None:
    channel = _channel(tmp_path / "history.sqlite3")

    await channel.send(
        OutboundMessage(
            channel="telegram",
            chat_id="-100123",
            content="сейчас +5",
            metadata={"is_group": True},
        )
    )

    assert channel._history.recent(-100123, 5) == [("@nanobot_test", "сейчас +5")]


@pytest.mark.asyncio
async def test_guest_final_answer_uses_answer_guest_query(tmp_path) -> None:
    channel = _channel(tmp_path / "history.sqlite3")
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
async def test_stream_end_writes_final_answer(tmp_path) -> None:
    channel = _channel(tmp_path / "history.sqlite3")
    buf = _StreamBuf(text="Ответ", message_id=5)
    channel._stream_bufs["-100123"] = buf

    await channel.send_delta(
        "-100123", "", {"_wants_stream": True, "is_group": True}, stream_end=True,
    )

    bot = channel._app.bot
    assert bot.edits[-1]["text"] == "Ответ"
    assert "-100123" not in channel._stream_bufs
    assert channel._history.recent(-100123, 1) == [("@nanobot_test", "Ответ")]

@pytest.mark.asyncio
async def test_private_chat_progress_stays_a_separate_message(tmp_path) -> None:
    channel = _channel(tmp_path / "history.sqlite3")
    msg = OutboundMessage(
        channel="telegram",
        chat_id="5349292657",
        content="Смотрю погоду",
        metadata={"_wants_stream": True, "is_group": False, "message_thread_id": 806432},
        event=ProgressEvent(content="Смотрю погоду", tool_hint=True),
    )

    await channel.send(msg)

    bot = channel._app.bot
    assert len(bot.sent) == 1
    assert bot.sent[0]["message_thread_id"] == 806432
    assert bot.edits == []
    assert channel._stream_bufs == {}
