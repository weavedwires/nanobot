"""Подпись и разбор Activity-вебхуков Nextcloud Talk.

Модуль не знает ни про nanobot, ни про HTTP: только JSON и HMAC, поэтому
тестируется без сервера и без сети.

Протокол снят с живого spreed 25.0.8 (``lib/Service/BotService.php``):

* Talk считает ``sha256-hmac`` над ``random + jsonBody`` секретом бота и шлёт
  POST на URL из ``occ talk:bot:install`` с заголовками
  ``X-Nextcloud-Talk-Random`` и ``X-Nextcloud-Talk-Signature``;
* тело — Activity: ``target.id`` — токен беседы, ``object.id`` — id сообщения,
  ``object.content`` — JSON-строка ``{"message": …, "parameters": …}``;
* сообщения самого бота не приходят («No bots for bots»), системные события
  приходят с ``type = "Activity"``.
"""

from __future__ import annotations

import hashlib
import hmac
import json
from dataclasses import dataclass, field
from typing import Any

RANDOM_HEADER = "X-Nextcloud-Talk-Random"
SIGNATURE_HEADER = "X-Nextcloud-Talk-Signature"
BACKEND_HEADER = "X-Nextcloud-Talk-Backend"

# Talk отвергает Random короче 32 символов и секреты вне 40..128.
MIN_RANDOM_LENGTH = 32
SECRET_MIN_LENGTH = 40
SECRET_MAX_LENGTH = 128

MESSAGE_ACTIVITY = "Create"
SYSTEM_ACTIVITY = "Activity"
REACTION_ACTIVITY = "Like"
UNDO_ACTIVITY = "Undo"


def signature(secret: str, random: str, payload: str | bytes) -> str:
    """SHA256-HMAC над ``random + payload`` — ровно так его считает Talk.

    Для вебхука payload — сырое тело запроса, для исходящего сообщения —
    текст сообщения (BotController проверяет подпись по ``$message``).
    """
    body = payload.encode() if isinstance(payload, str) else payload
    return hmac.new(secret.encode(), random.encode() + body, hashlib.sha256).hexdigest()


def verify_webhook(
    secret: str,
    *,
    random: str | None,
    checksum: str | None,
    payload: bytes,
) -> bool:
    """Проверить подпись входящего вебхука."""
    if not secret or not random or not checksum:
        return False
    if len(random) < MIN_RANDOM_LENGTH:
        return False
    expected = signature(secret, random, payload)
    return hmac.compare_digest(expected, checksum.strip().lower())


def secret_problem(secret: str) -> str | None:
    """Вернуть причину, по которой Talk не примет секрет, или None."""
    if not secret:
        return "секрет бота не задан"
    if not SECRET_MIN_LENGTH <= len(secret) <= SECRET_MAX_LENGTH:
        return (
            f"секрет бота должен быть {SECRET_MIN_LENGTH}..{SECRET_MAX_LENGTH} символов "
            f"(сейчас {len(secret)})"
        )
    return None


@dataclass(frozen=True)
class ChatActivity:
    """Одно событие беседы, приведённое к плоскому виду."""

    kind: str
    room_token: str
    room_name: str
    actor_type: str
    actor_id: str
    actor_name: str
    message_id: str
    text: str
    parameters: dict[str, Any] = field(default_factory=dict)
    published: str = ""
    reply_to_id: str = ""
    thread_id: int = 0
    media_type: str = "text/markdown"

    @property
    def is_message(self) -> bool:
        return self.kind == MESSAGE_ACTIVITY

    @property
    def sender_id(self) -> str:
        """Идентификатор автора без префикса типа: ``users/даня`` → ``даня``."""
        _, _, actor = self.actor_id.partition("/")
        return actor or self.actor_id

    @property
    def attachment_notes(self) -> list[str]:
        """Текстовые пометки о вложениях: у бота нет доступа к файлам беседы."""
        notes: list[str] = []
        for key in ("file", "object"):
            value = self.parameters.get(key)
            if isinstance(value, dict):
                name = value.get("name") or value.get("id")
                if name:
                    notes.append(f"[{key}: {name}]")
        return notes


def _as_dict(value: Any) -> dict[str, Any]:
    return value if isinstance(value, dict) else {}


def _note_content(note: dict[str, Any]) -> tuple[str, dict[str, Any]]:
    """Достать текст и параметры из ``object.content``.

    Содержимое — сериализованный JSON; если сервер прислал что-то иное,
    считаем его готовым текстом сообщения.
    """
    raw = note.get("content")
    if not isinstance(raw, str) or not raw:
        return "", {}
    try:
        content = json.loads(raw)
    except json.JSONDecodeError:
        return raw, {}
    if not isinstance(content, dict):
        return raw, {}
    text = content.get("message")
    parameters = content.get("parameters")
    return (text if isinstance(text, str) else ""), _as_dict(parameters)


def _reply_target(note: dict[str, Any]) -> str:
    """id сообщения, на которое отвечают (``inReplyTo`` — вложенный Note)."""
    reply = _as_dict(note.get("inReplyTo"))
    if not reply:
        return ""
    direct = reply.get("id")
    if direct:
        return str(direct)
    nested = _as_dict(reply.get("object")).get("id")
    return str(nested) if nested else ""


def parse_activity(payload: Any) -> ChatActivity | None:
    """Разобрать тело вебхука; None — если это не событие беседы."""
    if not isinstance(payload, dict):
        return None

    target = _as_dict(payload.get("target"))
    room_token = str(target.get("id") or "")
    if not room_token:
        return None

    actor = _as_dict(payload.get("actor"))
    note = _as_dict(payload.get("object"))
    text, parameters = _note_content(note)

    thread_raw = note.get("threadId")
    try:
        thread_id = int(thread_raw) if thread_raw else 0
    except (TypeError, ValueError):
        thread_id = 0

    return ChatActivity(
        kind=str(payload.get("type") or ""),
        room_token=room_token,
        room_name=str(target.get("name") or ""),
        actor_type=str(actor.get("type") or ""),
        actor_id=str(actor.get("id") or ""),
        actor_name=str(actor.get("name") or ""),
        message_id=str(note.get("id") or ""),
        text=text,
        parameters=parameters,
        published=str(payload.get("published") or ""),
        reply_to_id=_reply_target(note),
        thread_id=thread_id,
        media_type=str(note.get("mediaType") or "text/markdown"),
    )


def mentions(text: str, markers: list[str]) -> bool:
    """Есть ли в тексте один из триггеров упоминания бота."""
    folded = text.casefold()
    return any(marker.casefold() in folded for marker in markers if marker)


__all__ = [
    "BACKEND_HEADER",
    "ChatActivity",
    "MESSAGE_ACTIVITY",
    "MIN_RANDOM_LENGTH",
    "RANDOM_HEADER",
    "SECRET_MAX_LENGTH",
    "SECRET_MIN_LENGTH",
    "SIGNATURE_HEADER",
    "SYSTEM_ACTIVITY",
    "mentions",
    "parse_activity",
    "secret_problem",
    "signature",
    "verify_webhook",
]
