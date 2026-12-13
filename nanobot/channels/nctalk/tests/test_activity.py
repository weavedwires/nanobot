"""Тесты разбора Activity-вебхуков и подписи."""

from __future__ import annotations

import hashlib
import hmac
import json

from ..activity import (
    MIN_RANDOM_LENGTH,
    ChatActivity,
    mentions,
    parse_activity,
    secret_problem,
    signature,
    verify_webhook,
)

SECRET = "s" * 64
RANDOM = "r" * 64


def _activity_body(**overrides: object) -> dict[str, object]:
    body: dict[str, object] = {
        "type": "Create",
        "actor": {
            "type": "Person",
            "id": "users/даня",
            "name": "Даниил",
            "talkParticipantType": "3",
        },
        "object": {
            "type": "Note",
            "id": "4242",
            "name": "message",
            "content": json.dumps(
                {"message": "Эми, привет", "parameters": {}},
                ensure_ascii=False,
            ),
            "mediaType": "text/markdown",
        },
        "target": {"type": "Collection", "id": "abc123def", "name": "Дом"},
        "published": "2026-12-03T19:00:00+00:00",
    }
    body.update(overrides)
    return body


def test_signature_is_hmac_over_random_and_body() -> None:
    body = b'{"type":"Create"}'

    expected = hmac.new(SECRET.encode(), RANDOM.encode() + body, hashlib.sha256).hexdigest()

    assert signature(SECRET, RANDOM, body) == expected
    assert signature(SECRET, RANDOM, body) == signature(SECRET, RANDOM, body.decode())


def test_verify_webhook_accepts_talk_signature() -> None:
    body = b'{"type":"Create"}'
    checksum = signature(SECRET, RANDOM, body)

    assert verify_webhook(SECRET, random=RANDOM, checksum=checksum, payload=body)
    assert verify_webhook(SECRET, random=RANDOM, checksum=checksum.upper(), payload=body)


def test_verify_webhook_rejects_bad_input() -> None:
    body = b'{"type":"Create"}'
    checksum = signature(SECRET, RANDOM, body)

    assert not verify_webhook(SECRET, random=RANDOM, checksum=checksum, payload=body + b" ")
    assert not verify_webhook("x" * 64, random=RANDOM, checksum=checksum, payload=body)
    assert not verify_webhook(SECRET, random="short", checksum=checksum, payload=body)
    assert not verify_webhook(SECRET, random=None, checksum=checksum, payload=body)
    assert not verify_webhook(SECRET, random=RANDOM, checksum=None, payload=body)
    assert not verify_webhook("", random=RANDOM, checksum=checksum, payload=body)
    assert len(RANDOM) >= MIN_RANDOM_LENGTH


def test_secret_problem_reports_talk_limits() -> None:
    assert secret_problem("") == "секрет бота не задан"
    assert secret_problem("short") is not None
    assert secret_problem(SECRET) is None
    assert secret_problem("x" * 129) is not None


def test_parse_activity_reads_message() -> None:
    activity = parse_activity(_activity_body())

    assert activity is not None
    assert activity.is_message
    assert activity.room_token == "abc123def"
    assert activity.room_name == "Дом"
    assert activity.sender_id == "даня"
    assert activity.actor_name == "Даниил"
    assert activity.message_id == "4242"
    assert activity.text == "Эми, привет"
    assert activity.media_type == "text/markdown"
    assert activity.reply_to_id == ""
    assert activity.thread_id == 0


def test_parse_activity_marks_system_messages() -> None:
    activity = parse_activity(_activity_body(type="Activity"))

    assert activity is not None
    assert not activity.is_message


def test_parse_activity_requires_target() -> None:
    assert parse_activity({"type": "Create", "object": {"id": "1"}}) is None
    assert parse_activity(None) is None
    assert parse_activity("Create") is None


def test_parse_activity_survives_plain_text_content() -> None:
    body = _activity_body()
    body["object"] = {  # type: ignore[index]
        "type": "Note",
        "id": "7",
        "content": "просто текст",
        "mediaType": "text/plain",
    }

    activity = parse_activity(body)

    assert activity is not None
    assert activity.text == "просто текст"
    assert activity.parameters == {}


def test_parse_activity_reads_reply_and_thread() -> None:
    body = _activity_body()
    body["object"] = {  # type: ignore[index]
        "type": "Note",
        "id": "9",
        "content": json.dumps({"message": "ответ", "parameters": {}}),
        "threadId": 31,
        "inReplyTo": {"type": "Note", "id": "8", "name": "message"},
    }

    activity = parse_activity(body)

    assert activity is not None
    assert activity.reply_to_id == "8"
    assert activity.thread_id == 31


def test_parse_activity_reads_nested_reply_target() -> None:
    body = _activity_body()
    body["object"] = {  # type: ignore[index]
        "type": "Note",
        "id": "9",
        "content": json.dumps({"message": "ответ", "parameters": {}}),
        "inReplyTo": {"type": "Note", "object": {"type": "Note", "id": "5"}},
    }

    activity = parse_activity(body)

    assert activity is not None
    assert activity.reply_to_id == "5"


def test_attachment_notes_name_files() -> None:
    activity = ChatActivity(
        kind="Create",
        room_token="abc",
        room_name="Дом",
        actor_type="Person",
        actor_id="users/даня",
        actor_name="Даниил",
        message_id="1",
        text="",
        parameters={"file": {"type": "file", "id": "17", "name": "отчёт.pdf"}},
    )

    assert activity.attachment_notes == ["[file: отчёт.pdf]"]


def test_mentions_matches_any_marker() -> None:
    assert mentions("Эми, как дела?", ["эми"])
    assert mentions("@ЭМИ привет", ["@эми"])
    assert not mentions("как дела?", ["@эми"])
    assert not mentions("что угодно", [])
