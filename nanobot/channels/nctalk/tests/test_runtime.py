"""Тесты канала: конфиг, поведение отправки, фильтры и приём вебхуков."""

from __future__ import annotations

import asyncio
import json
from typing import Any

import httpx
import pytest
from nanobot.bus.events import OutboundMessage
from nanobot.bus.outbound_events import ProgressEvent

from ..activity import RANDOM_HEADER, SIGNATURE_HEADER, signature
from ..client import TalkApiError
from ..runtime import NcTalkChannel, NcTalkConfig

SECRET = "s" * 64
ROOM = "abc123def"
BASE_URL = "https://nc.example"


class FakeClient:
    """Заглушка Bot API: запоминает отправленные сообщения."""

    def __init__(self, error: Exception | None = None) -> None:
        self.sent: list[dict[str, Any]] = []
        self._error = error

    async def send_message(
        self,
        room_token: str,
        message: str,
        *,
        reply_to: int = 0,
        silent: bool = False,
    ) -> dict[str, Any]:
        if self._error is not None:
            raise self._error
        self.sent.append({"room": room_token, "message": message, "reply_to": reply_to})
        return {}

    async def aclose(self) -> None:
        return None


def _channel(config: dict[str, Any] | None = None, *, bus: Any = None) -> NcTalkChannel:
    channel = NcTalkChannel(
        {"baseUrl": BASE_URL, "secret": SECRET, **(config or {})},
        bus=bus,
    )
    channel._client = FakeClient()
    return channel


def _text(content: str, metadata: dict[str, Any] | None = None) -> OutboundMessage:
    return OutboundMessage(
        channel="nctalk", chat_id=ROOM, content=content, metadata=metadata or {}
    )


def _exec_hint(content: str = "read_file(x)") -> OutboundMessage:
    return OutboundMessage(
        channel="nctalk",
        chat_id=ROOM,
        content=content,
        event=ProgressEvent(
            content=content,
            tool_hint=True,
            tool_events=[
                {
                    "version": 1,
                    "phase": "start",
                    "call_id": "c1",
                    "name": "exec",
                    "arguments": {"command": "ls -la"},
                }
            ],
        ),
    )


def _sent(channel: NcTalkChannel) -> list[dict[str, Any]]:
    client = channel._client
    assert isinstance(client, FakeClient)
    return client.sent


def test_config_accepts_camel_case_aliases() -> None:
    config = NcTalkConfig(
        **{
            "baseUrl": BASE_URL,
            "secret": SECRET,
            "listenHost": "172.18.0.1",
            "listenPort": 8011,
            "mentionNames": ["@эми"],
            "allowFrom": ["даня"],
            "allowRooms": [ROOM],
            "groupPolicy": "open",
            "replyToMessage": True,
            "showReasoning": True,
            "sendToolHints": False,
            "toolHintMaxLength": 30,
        }
    )

    assert config.base_url == BASE_URL
    assert config.secret == SECRET
    assert config.listen_host == "172.18.0.1"
    assert config.listen_port == 8011
    assert config.mention_names == ["@эми"]
    assert config.allow_from == ["даня"]
    assert config.allow_rooms == [ROOM]
    assert config.group_policy == "open"
    assert config.reply_to_message is True
    assert config.show_reasoning is True
    assert config.send_tool_hints is False
    assert config.tool_hint_max_length == 30


def test_default_config_shape() -> None:
    defaults = NcTalkChannel.default_config()

    assert defaults["enabled"] is False
    assert defaults["listenPort"] == 8011
    assert defaults["listenPath"] == "/nctalk"
    assert defaults["groupPolicy"] == "mention"
    assert defaults["showReasoning"] is False
    assert defaults["sendToolHints"] is True
    assert defaults["toolHintMaxLength"] == 0
    assert defaults["maxMessageChars"] == 32000


def test_listen_path_must_be_absolute() -> None:
    with pytest.raises(ValueError):
        NcTalkConfig(baseUrl=BASE_URL, secret=SECRET, listenPath="nctalk")


async def test_send_posts_whole_answer() -> None:
    channel = _channel()

    await channel.send(_text("ответ"))

    assert _sent(channel) == [{"room": ROOM, "message": "ответ", "reply_to": 0}]


async def test_send_splits_long_answer() -> None:
    channel = _channel({"maxMessageChars": 10})

    await channel.send(_text("x" * 25))

    messages = [item["message"] for item in _sent(channel)]
    assert messages == ["x" * 10, "x" * 10, "x" * 5]


async def test_send_replies_when_configured() -> None:
    channel = _channel({"replyToMessage": True})

    await channel.send(_text("ответ", {"message_id": "77"}))

    assert _sent(channel)[0]["reply_to"] == 77


async def test_send_reply_target_must_be_numeric() -> None:
    channel = _channel({"replyToMessage": True})

    await channel.send(_text("ответ", {"message_id": "не-число"}))

    assert _sent(channel)[0]["reply_to"] == 0


async def test_send_propagates_delivery_error() -> None:
    channel = _channel()
    channel._client = FakeClient(error=TalkApiError("нет связи", status_code=502))

    with pytest.raises(TalkApiError):
        await channel.send(_text("ответ"))


async def test_empty_answer_is_skipped() -> None:
    channel = _channel()

    await channel.send(_text(""))

    assert _sent(channel) == []


async def test_progress_reasoning_events_are_skipped() -> None:
    channel = _channel()

    await channel.send(
        OutboundMessage(
            channel="nctalk",
            chat_id=ROOM,
            content="думаю",
            event=ProgressEvent(reasoning=True, content="думаю"),
        )
    )

    assert _sent(channel) == []


async def test_reasoning_is_off_by_default() -> None:
    channel = _channel()

    await channel.send_reasoning_delta(ROOM, "думаю")
    await channel.send_reasoning_end(ROOM)

    assert _sent(channel) == []


async def test_reasoning_is_sent_as_one_message_when_enabled() -> None:
    channel = _channel({"showReasoning": True})

    await channel.send_reasoning_delta(ROOM, "думаю ")
    await channel.send_reasoning_delta(ROOM, "долго")
    await channel.send_reasoning_end(ROOM)

    assert [item["message"] for item in _sent(channel)] == ["думаю долго"]


async def test_tool_hint_is_sent_from_payload() -> None:
    channel = _channel()

    await channel.send(_exec_hint())

    assert [item["message"] for item in _sent(channel)] == ["$ ls -la"]


async def test_tool_hints_can_be_disabled() -> None:
    channel = _channel({"sendToolHints": False})

    await channel.send(_exec_hint())

    assert _sent(channel) == []


async def test_tool_hint_length_can_be_limited() -> None:
    channel = _channel({"toolHintMaxLength": 5})

    await channel.send(_exec_hint())

    message = _sent(channel)[0]["message"]
    assert message.endswith("…")
    assert len(message) < len("$ ls -la")


async def test_tool_hint_falls_back_to_event_content() -> None:
    channel = _channel()
    message = OutboundMessage(
        channel="nctalk",
        chat_id=ROOM,
        content="read_file(x)",
        event=ProgressEvent(content="read_file(x)", tool_hint=True, tool_events=None),
    )

    await channel.send(message)

    assert _sent(channel)[0]["message"] == "read_file(x)"


@pytest.mark.parametrize(
    ("policy", "text", "expected"),
    [
        ("mention", "Эми, привет", True),
        ("mention", "привет", False),
        ("open", "привет", True),
    ],
)
def test_group_policy_decides_whether_to_answer(
    policy: str, text: str, expected: bool
) -> None:
    channel = _channel({"groupPolicy": policy, "displayName": "Эми"})

    assert channel._should_answer(text) is expected


def test_mention_names_extend_triggers() -> None:
    channel = _channel({"displayName": "Эми", "mentionNames": ["@bot"]})

    assert channel._triggers() == ["Эми", "@bot"]
    assert channel._should_answer("@bot помоги")
    assert channel._should_answer("Эми, помоги")


async def test_dispatch_skips_rooms_outside_allow_list() -> None:
    channel = _channel({"allowRooms": ["other"]})
    calls: list[tuple[str, str, str]] = []

    async def handle(sender_id: str, chat_id: str, content: str, **_: Any) -> bool:
        calls.append((sender_id, chat_id, content))
        return True

    channel._handle_message = handle  # type: ignore[method-assign]

    await channel._dispatch(_activity())

    assert calls == []


async def test_dispatch_ignores_messages_without_mention() -> None:
    channel = _channel()
    calls: list[tuple[str, str, str]] = []

    async def handle(sender_id: str, chat_id: str, content: str, **_: Any) -> bool:
        calls.append((sender_id, chat_id, content))
        return True

    channel._handle_message = handle  # type: ignore[method-assign]

    await channel._dispatch(_activity(message="просто болтаем"))

    assert calls == []


async def test_dispatch_answers_mention_with_metadata() -> None:
    channel = _channel({"displayName": "Эми"})
    seen: list[dict[str, Any]] = []

    async def handle(sender_id: str, chat_id: str, content: str, **kwargs: Any) -> bool:
        seen.append(
            {
                "sender": sender_id,
                "chat": chat_id,
                "content": content,
                "metadata": kwargs.get("metadata"),
                "is_dm": kwargs.get("is_dm"),
            }
        )
        return True

    channel._handle_message = handle  # type: ignore[method-assign]

    await channel._dispatch(_activity())

    assert seen == [
        {
            "sender": "даня",
            "chat": ROOM,
            "content": "Эми, привет",
            "metadata": {
                "message_id": "4242",
                "is_group": True,
                "room_token": ROOM,
                "room_name": "Дом",
                "sender_name": "Даниил",
                "reply_to_id": "",
                "thread_id": 0,
                "nctalk_kind": "Create",
            },
            "is_dm": True,
        }
    ]


async def test_dispatch_survives_handler_failure() -> None:
    channel = _channel()

    async def handle(*_: Any, **__: Any) -> bool:
        raise RuntimeError("агент упал")

    channel._handle_message = handle  # type: ignore[method-assign]

    await channel._dispatch(_activity())


def _activity(message: str = "Эми, привет") -> Any:
    from ..activity import parse_activity

    return parse_activity(
        {
            "type": "Create",
            "actor": {"type": "Person", "id": "users/даня", "name": "Даниил"},
            "object": {
                "type": "Note",
                "id": "4242",
                "name": "message",
                "content": json.dumps(
                    {"message": message, "parameters": {}}, ensure_ascii=False
                ),
                "mediaType": "text/markdown",
            },
            "target": {"type": "Collection", "id": ROOM, "name": "Дом"},
            "published": "2026-12-03T19:00:00+00:00",
        }
    )


def _signed_body(body: bytes) -> tuple[str, dict[str, str]]:
    random = "r" * 64
    return random, {
        RANDOM_HEADER: random,
        SIGNATURE_HEADER: signature(SECRET, random, body),
        "Content-Type": "application/json",
    }


async def _wait_for(predicate: Any, *, attempts: int = 200) -> None:
    for _ in range(attempts):
        if predicate():
            return
        await asyncio.sleep(0.01)
    raise AssertionError("условие не выполнилось")


async def test_webhook_server_accepts_signed_message() -> None:
    channel = _channel({"listenHost": "127.0.0.1", "listenPort": 0, "groupPolicy": "open"})
    calls: list[tuple[str, str, str]] = []

    async def handle(sender_id: str, chat_id: str, content: str, **_: Any) -> bool:
        calls.append((sender_id, chat_id, content))
        return True

    channel._handle_message = handle  # type: ignore[method-assign]

    task = asyncio.create_task(channel.start())
    await _wait_for(lambda: channel._runner is not None and bool(channel._runner.addresses))
    port = channel._runner.addresses[0][1]  # type: ignore[union-attr]

    body = json.dumps(_activity_body()).encode()
    _, headers = _signed_body(body)
    async with httpx.AsyncClient() as client:
        response = await client.post(
            f"http://127.0.0.1:{port}/nctalk", content=body, headers=headers
        )
        health = await client.get(f"http://127.0.0.1:{port}/nctalk/health")

    await _wait_for(lambda: bool(calls))
    await channel.stop()
    await asyncio.wait_for(task, timeout=5)

    assert response.status_code == 200
    assert health.status_code == 200
    assert calls == [("даня", ROOM, "Эми, привет")]


async def test_webhook_server_rejects_unsigned_request() -> None:
    channel = _channel({"listenHost": "127.0.0.1", "listenPort": 0, "groupPolicy": "open"})

    task = asyncio.create_task(channel.start())
    await _wait_for(lambda: channel._runner is not None and bool(channel._runner.addresses))
    port = channel._runner.addresses[0][1]  # type: ignore[union-attr]

    async with httpx.AsyncClient() as client:
        response = await client.post(
            f"http://127.0.0.1:{port}/nctalk",
            content=json.dumps(_activity_body()).encode(),
            headers={RANDOM_HEADER: "r" * 64, SIGNATURE_HEADER: "0" * 64},
        )

    await channel.stop()
    await asyncio.wait_for(task, timeout=5)

    assert response.status_code == 401


def _activity_body() -> dict[str, Any]:
    return {
        "type": "Create",
        "actor": {"type": "Person", "id": "users/даня", "name": "Даниил"},
        "object": {
            "type": "Note",
            "id": "4242",
            "name": "message",
            "content": json.dumps(
                {"message": "Эми, привет", "parameters": {}}, ensure_ascii=False
            ),
            "mediaType": "text/markdown",
        },
        "target": {"type": "Collection", "id": ROOM, "name": "Дом"},
        "published": "2026-12-03T19:00:00+00:00",
    }


def test_start_requires_secret() -> None:
    channel = NcTalkChannel({"baseUrl": BASE_URL, "secret": ""}, bus=None)

    with pytest.raises(ValueError):
        channel._require_config()
