"""Тесты клиента Bot API: адрес, подпись, разбор OCS-ошибок."""

from __future__ import annotations

import json

import httpx
import pytest

from ..activity import signature
from ..client import TalkApiError, TalkBotClient

SECRET = "s" * 64
ROOM = "abc123def"
BASE_URL = "https://nc.example"


@pytest.fixture
def calls() -> list[dict[str, object]]:
    return []


def _ok(data: dict[str, object]) -> httpx.Response:
    return httpx.Response(
        201,
        json={"ocs": {"meta": {"status": "ok", "statuscode": 200}, "data": data}},
    )


def _client(calls: list[dict[str, object]], response: httpx.Response) -> TalkBotClient:
    def handler(request: httpx.Request) -> httpx.Response:
        calls.append(
            {
                "url": str(request.url),
                "headers": request.headers,
                "body": json.loads(request.content) if request.content else {},
            }
        )
        return response

    return TalkBotClient(BASE_URL, SECRET, transport=httpx.MockTransport(handler))


async def test_send_message_signs_text(calls: list[dict[str, object]]) -> None:
    client = _client(calls, _ok({"id": 5}))

    data = await client.send_message(ROOM, "привет", reply_to=42)
    await client.aclose()

    assert data == {"id": 5}
    assert len(calls) == 1
    call = calls[0]
    assert str(call["url"]) == (
        f"{BASE_URL}/ocs/v2.php/apps/spreed/api/v1/bot/{ROOM}/message"
    )
    headers = call["headers"]
    assert isinstance(headers, httpx.Headers)
    assert headers["ocs-apirequest"] == "true"
    random = headers["x-nextcloud-talk-bot-random"]
    assert len(random) >= 64
    assert headers["x-nextcloud-talk-bot-signature"] == signature(SECRET, random, "привет")
    assert call["body"] == {"message": "привет", "replyTo": 42}


async def test_send_message_without_reply_keeps_body_minimal(
    calls: list[dict[str, object]],
) -> None:
    client = _client(calls, _ok({}))

    await client.send_message(ROOM, "ок", silent=True)
    await client.aclose()

    assert calls[0]["body"] == {"message": "ок", "silent": True}


async def test_ask_features_signs_room_token(calls: list[dict[str, object]]) -> None:
    client = _client(calls, _ok({"features": 3}))

    features = await client.ask_features(ROOM)
    await client.aclose()

    assert features == 3
    call = calls[0]
    assert str(call["url"]).endswith("/bot/ask-features")
    headers = call["headers"]
    assert isinstance(headers, httpx.Headers)
    random = headers["x-nextcloud-talk-bot-random"]
    assert headers["x-nextcloud-talk-bot-signature"] == signature(SECRET, random, ROOM)
    assert call["body"] == {"token": ROOM}


async def test_ocs_failure_raises_with_status(calls: list[dict[str, object]]) -> None:
    response = httpx.Response(
        401,
        json={
            "ocs": {
                "meta": {
                    "status": "failure",
                    "statuscode": 401,
                    "message": "Signature is invalid",
                }
            }
        },
    )
    client = _client(calls, response)

    with pytest.raises(TalkApiError) as error:
        await client.send_message(ROOM, "привет")
    await client.aclose()

    assert error.value.status_code == 401
    assert "Signature is invalid" in str(error.value)


async def test_non_json_answer_raises(calls: list[dict[str, object]]) -> None:
    client = _client(calls, httpx.Response(502, text="<html>bad gateway</html>"))

    with pytest.raises(TalkApiError) as error:
        await client.send_message(ROOM, "привет")
    await client.aclose()

    assert error.value.status_code == 502


async def test_transport_error_raises(calls: list[dict[str, object]]) -> None:
    def handler(request: httpx.Request) -> httpx.Response:
        raise httpx.ConnectError("нет связи")

    client = TalkBotClient(BASE_URL, SECRET, transport=httpx.MockTransport(handler))

    with pytest.raises(TalkApiError) as error:
        await client.send_message(ROOM, "привет")
    await client.aclose()

    assert error.value.status_code is None
    assert "недоступен" in str(error.value)
