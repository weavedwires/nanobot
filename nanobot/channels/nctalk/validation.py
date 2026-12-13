"""Проверка настроек канала Nextcloud Talk для WebUI.

Полностью проверить бота нельзя: Bot API отвечает только на подписанные
запросы в конкретную беседу, а регистрация бота видна лишь самому серверу.
Здесь проверяется то, что видно снаружи: сервер Nextcloud по ``baseUrl``,
формат секрета и адрес вебхука.
"""

from __future__ import annotations

from typing import Any

import httpx
from nanobot.channels.contracts import ChannelValidationContext
from nanobot.channels.validation import (
    check,
    required_checks,
    status_from_checks,
    string_value,
)

from .activity import SECRET_MAX_LENGTH, SECRET_MIN_LENGTH

_TIMEOUT_SECONDS = 4.0


def _status(base_url: str) -> dict[str, Any]:
    with httpx.Client(timeout=_TIMEOUT_SECONDS) as client:
        response = client.get(f"{base_url.rstrip('/')}/status.php")
        response.raise_for_status()
        data = response.json()
    return data if isinstance(data, dict) else {}


def _install_hint(base_url: str, listen_host: str, listen_port: int, path: str) -> str:
    return (
        "Зарегистрируйте бота на сервере: "
        f'occ talk:bot:install "<имя>" "<секрет>" '
        f'"http://{listen_host}:{listen_port}{path}" -f webhook -f response, '
        f"затем occ talk:bot:setup <id> <токен беседы> (сервер {base_url})."
    )


def validate(values: dict[str, Any], context: ChannelValidationContext) -> dict[str, Any]:
    checks, missing = required_checks("nctalk", values)

    base_url = string_value(values.get("baseUrl")).rstrip("/")
    secret = string_value(values.get("secret"))
    listen_host = string_value(values.get("listenHost")) or "127.0.0.1"
    listen_port = string_value(values.get("listenPort")) or "8011"
    listen_path = string_value(values.get("listenPath")) or "/nctalk"
    identity: dict[str, Any] | None = None

    if base_url and not base_url.startswith(("http://", "https://")):
        checks.append(
            check(
                "base_url",
                "Адрес Nextcloud",
                "fail",
                "baseUrl должен начинаться с http:// или https://.",
            )
        )
    elif base_url:
        try:
            data = _status(base_url)
        except httpx.HTTPError as exc:
            checks.append(
                check(
                    "base_url",
                    "Адрес Nextcloud",
                    "fail",
                    f"status.php не ответил: {exc.__class__.__name__}.",
                )
            )
        else:
            product = string_value(data.get("productname")) or "Nextcloud"
            version = string_value(data.get("versionstring"))
            checks.append(
                check(
                    "base_url",
                    "Адрес Nextcloud",
                    "pass",
                    f"{product} {version}".strip() + " отвечает на status.php.",
                )
            )
            identity = {"name": product, "account": base_url}

    if secret:
        if SECRET_MIN_LENGTH <= len(secret) <= SECRET_MAX_LENGTH:
            checks.append(
                check(
                    "bot_secret",
                    "Секрет бота",
                    "pass",
                    f"Длина {len(secret)} символов — Talk такой секрет примет.",
                )
            )
        else:
            checks.append(
                check(
                    "bot_secret",
                    "Секрет бота",
                    "fail",
                    f"Нужно {SECRET_MIN_LENGTH}..{SECRET_MAX_LENGTH} символов, "
                    f"сейчас {len(secret)}.",
                )
            )

    if base_url and secret:
        checks.append(
            check(
                "bot_install",
                "Регистрация бота",
                "warn",
                _install_hint(base_url, listen_host, int(listen_port or 0), listen_path),
            )
        )
        checks.append(
            check(
                "webhook_endpoint",
                "Приём вебхуков",
                "pass",
                f"Канал слушает http://{listen_host}:{listen_port}{listen_path}.",
            )
        )

    if identity is None:
        return status_from_checks("nctalk", checks, missing)
    return status_from_checks("nctalk", checks, missing, identity=identity)


__all__ = ["validate"]
