"""HTTP-клиент Bot API Nextcloud Talk.

Бот отвечает не на вебхук, а отдельным запросом: Talk ждёт от вебхука только
200 в пределах 5 секунд, поэтому текст ответа уходит через Bot API.

Адреса и подпись сняты с живого spreed 25.0.8
(``lib/Controller/BotController.php``, ``openapi-bots.json``):

* ``POST /ocs/v2.php/apps/spreed/api/v1/bot/{roomToken}/message`` —
  тело ``{"message": …}`` плюс необязательные ``replyTo``/``silent``;
* заголовки ``X-Nextcloud-Talk-Bot-Random`` и ``X-Nextcloud-Talk-Bot-Signature``,
  где подпись — HMAC над ``random + текст сообщения`` (не над JSON);
* обязательный ``OCS-APIRequest: true``.
"""

from __future__ import annotations

import secrets
from typing import Any

import httpx

from .activity import signature

BOT_API_PREFIX = "/ocs/v2.php/apps/spreed/api/v1/bot"

# Random короче 32 символов Talk отвергает; 32 байта дают 64 hex-символа.
RANDOM_BYTES = 32

DEFAULT_TIMEOUT_S = 15.0


class TalkApiError(RuntimeError):
    """Ошибка Bot API: ответ >= 400 или недоступный сервер."""

    def __init__(self, message: str, *, status_code: int | None = None) -> None:
        super().__init__(message)
        self.status_code = status_code


class TalkBotClient:
    """Тонкая обёртка над Bot API: подпись запросов и разбор OCS-конверта."""

    def __init__(
        self,
        base_url: str,
        secret: str,
        *,
        timeout: float = DEFAULT_TIMEOUT_S,
        verify_tls: bool = True,
        transport: httpx.AsyncBaseTransport | None = None,
    ) -> None:
        self._secret = secret
        self._client = httpx.AsyncClient(
            base_url=base_url.rstrip("/"),
            timeout=timeout,
            verify=verify_tls,
            transport=transport,
            headers={"OCS-APIRequest": "true", "Accept": "application/json"},
        )

    async def aclose(self) -> None:
        await self._client.aclose()

    async def send_message(
        self,
        room_token: str,
        message: str,
        *,
        reply_to: int = 0,
        silent: bool = False,
    ) -> dict[str, Any]:
        """Отправить сообщение в беседу от имени бота."""
        body: dict[str, Any] = {"message": message}
        if reply_to:
            body["replyTo"] = int(reply_to)
        if silent:
            body["silent"] = True
        return await self._post(
            f"{BOT_API_PREFIX}/{room_token}/message",
            body,
            signed_text=message,
        )

    async def ask_features(self, room_token: str) -> int:
        """Какие features включены у бота в этой беседе (битовая маска)."""
        data = await self._post(
            f"{BOT_API_PREFIX}/ask-features",
            {"token": room_token},
            signed_text=room_token,
        )
        try:
            return int(data.get("features") or 0)
        except (TypeError, ValueError):
            return 0

    def _signed_headers(self, signed_text: str) -> dict[str, str]:
        random = secrets.token_hex(RANDOM_BYTES)
        return {
            "X-Nextcloud-Talk-Bot-Random": random,
            "X-Nextcloud-Talk-Bot-Signature": signature(self._secret, random, signed_text),
        }

    async def _post(
        self,
        path: str,
        body: dict[str, Any],
        *,
        signed_text: str,
    ) -> dict[str, Any]:
        try:
            response = await self._client.post(
                path,
                json=body,
                headers=self._signed_headers(signed_text),
            )
        except httpx.HTTPError as exc:
            raise TalkApiError(f"Nextcloud Talk недоступен: {exc}") from exc
        return _ocs_payload(response)


def _ocs_payload(response: httpx.Response) -> dict[str, Any]:
    """Развернуть OCS-конверт и поднять ошибку на неуспешный статус."""
    try:
        body = response.json()
    except ValueError as exc:
        raise TalkApiError(
            f"Nextcloud Talk вернул не JSON (HTTP {response.status_code})",
            status_code=response.status_code,
        ) from exc

    ocs = body.get("ocs") if isinstance(body, dict) else None
    meta = ocs.get("meta") if isinstance(ocs, dict) else None
    meta = meta if isinstance(meta, dict) else {}
    status_code = meta.get("statuscode")
    status_code = status_code if isinstance(status_code, int) else response.status_code
    if status_code >= 400 or (response.status_code >= 400 and status_code < 400):
        raise TalkApiError(
            str(meta.get("message") or f"HTTP {response.status_code}"),
            status_code=status_code,
        )

    data = ocs.get("data") if isinstance(ocs, dict) else None
    return data if isinstance(data, dict) else {}


__all__ = ["DEFAULT_TIMEOUT_S", "TalkApiError", "TalkBotClient"]
