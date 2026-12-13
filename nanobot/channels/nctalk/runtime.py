"""Канал Nextcloud Talk: приём вебхуков бота и ответы через Bot API.

Установка бота на сервере (однократно, через ``occ``):

    occ talk:bot:install "Эми" "<секрет 40..128 символов>" \
        "http://172.18.0.1:8011/nctalk" -f webhook -f response
    occ talk:bot:setup <id бота> <токен беседы>

Особенности транспорта, задающие устройство канала:

* Talk ждёт от вебхука ответ за 5 секунд, поэтому канал отвечает 200 сразу,
  а ход агента запускает задачей;
* Bot API умеет только слать новые сообщения, реакции и спросить features —
  редактирования нет, поэтому ``streaming`` в канале не поддерживается:
  ответ уходит целиком, длинный текст режется на несколько сообщений;
* размышления модели и подсказки о вызовах инструментов отправляются
  отдельными сообщениями (``showReasoning`` / ``sendToolHints``), потому что
  дописать их в уже отправленное сообщение нельзя.
"""

from __future__ import annotations

import asyncio
import contextlib
import json
from pathlib import Path
from typing import Any, Literal

from aiohttp import web
from nanobot.bus.events import OutboundMessage
from nanobot.bus.outbound_events import ProgressEvent
from nanobot.bus.queue import MessageBus
from nanobot.channels.base import BaseChannel
from nanobot.config.network import NetworkConfig
from nanobot.config.schema import Base
from nanobot.providers.base import ToolCallRequest
from nanobot.utils.tool_hints import format_tool_hints
from pydantic import Field, field_validator

from .activity import (
    BACKEND_HEADER,
    RANDOM_HEADER,
    SIGNATURE_HEADER,
    ChatActivity,
    mentions,
    parse_activity,
    secret_problem,
    verify_webhook,
)
from .attachments import (
    Attachment,
    AttachmentStore,
    FetchResult,
    describe_results,
    from_parameters,
    from_text,
    merge,
)
from .client import TalkBotClient
from .formatting import split_message

# spreed lib/Chat/ChatManager::MAX_CHAT_LENGTH — длиннее сервер не примет.
MAX_MESSAGE_CHARS = 32_000
UNLIMITED_HINT_LENGTH = 100_000
SHUTDOWN_TIMEOUT_S = 10.0
HEALTH_SUFFIX = "/health"


class NcTalkConfig(Base):
    """Конфигурация канала Nextcloud Talk."""

    enabled: bool = False
    base_url: str = ""
    secret: str = ""
    listen_host: str = "127.0.0.1"
    listen_port: int = Field(default=8011, ge=0, le=65535)  # 0 — свободный порт (тесты)
    listen_path: str = "/nctalk"
    display_name: str = "nanobot"
    mention_names: list[str] = Field(default_factory=list)
    allow_from: list[str] = Field(default_factory=list)
    allow_rooms: list[str] = Field(default_factory=list)
    group_policy: Literal["mention", "open"] = "mention"
    reply_to_message: bool = False
    show_reasoning: bool = False
    send_tool_hints: bool = True
    tool_hint_max_length: int = 0
    max_message_chars: int = Field(default=MAX_MESSAGE_CHARS, ge=1)
    request_timeout: float = Field(default=15.0, gt=0)
    verify_tls: bool = True
    # локальный маунт WebDAV-диска бота: оттуда читаются приватные шаринги
    dav_root: str = ""
    # куда складывать скачанное; пусто — ~/.nanobot/media/nctalk
    media_root: str = ""
    max_attachment_bytes: int = Field(default=25 * 1024 * 1024, ge=0)
    attachment_timeout: float = Field(default=30.0, gt=0)
    attachment_keep_days: int = Field(default=7, ge=0)

    @field_validator("listen_path")
    @classmethod
    def _listen_path_must_be_absolute(cls, value: str) -> str:
        path = value.strip()
        if not path.startswith("/"):
            raise ValueError('listen_path должен начинаться с "/"')
        return path.rstrip("/") or "/"


class NcTalkChannel(BaseChannel):
    """Канал бесед Nextcloud Talk."""

    name = "nctalk"
    display_name = "Nextcloud Talk"

    def __init__(
        self,
        config: Any,
        bus: MessageBus,
        *,
        network: NetworkConfig | None = None,
    ) -> None:
        if isinstance(config, dict):
            config = NcTalkConfig.model_validate(config)
        super().__init__(config, bus, network=network)

        self._client: TalkBotClient | None = None
        self._runner: web.AppRunner | None = None
        self._tasks: set[asyncio.Task[None]] = set()
        self._reasoning: dict[str, list[str]] = {}
        self._room_names: dict[str, str] = {}
        self._stop_event = asyncio.Event()
        self._finished = asyncio.Event()

    @classmethod
    def default_config(cls) -> dict[str, Any]:
        return NcTalkConfig().model_dump(by_alias=True)

    async def start(self) -> None:
        """Поднять приём вебхуков и держать канал до остановки."""
        self._require_config()
        self._client = TalkBotClient(
            self.config.base_url,
            self.config.secret,
            timeout=self.config.request_timeout,
            verify_tls=self.config.verify_tls,
        )
        self._runner = await self._start_server()
        self._stop_event.clear()
        self._finished.clear()
        self._running = True
        self.logger.info(
            "Nextcloud Talk слушает http://{}{} (вебхук бота)",
            self._listen_address(self._runner),
            self.config.listen_path,
        )
        try:
            await self._stop_event.wait()
        finally:
            self._running = False
            await self._shutdown()
            self._finished.set()

    async def stop(self) -> None:
        """Попросить канал завершиться и дождаться его уборки."""
        self._running = False
        self._stop_event.set()
        if not (self._runner or self._client):
            return
        with contextlib.suppress(asyncio.TimeoutError):
            await asyncio.wait_for(self._finished.wait(), timeout=SHUTDOWN_TIMEOUT_S)

    async def send(self, msg: OutboundMessage) -> None:
        """Отправить ответ агента: одно сообщение на каждый кусок текста."""
        event = msg.event
        if isinstance(event, ProgressEvent):
            if event.reasoning or event.reasoning_delta or event.reasoning_end:
                return
            if event.tool_hint:
                if not self.config.send_tool_hints:
                    return
                content = self._render_tool_hint(event, msg.content)
            else:
                content = msg.content
        else:
            content = msg.content
        if not content:
            return
        await self._send_text(msg.chat_id, content, metadata=msg.metadata)

    async def send_reasoning_delta(
        self,
        chat_id: str,
        delta: str,
        metadata: dict[str, Any] | None = None,
        *,
        stream_id: str | None = None,
    ) -> None:
        """Копить размышления: редактировать сообщение Talk боту нельзя."""
        if not self.config.show_reasoning or not delta:
            return
        self._reasoning.setdefault(chat_id, []).append(delta)

    async def send_reasoning_end(
        self,
        chat_id: str,
        metadata: dict[str, Any] | None = None,
        *,
        stream_id: str | None = None,
    ) -> None:
        """Отправить накопленные размышления одним сообщением."""
        text = "".join(self._reasoning.pop(chat_id, []))
        if not self.config.show_reasoning or not text.strip():
            return
        await self._send_text(chat_id, text.strip(), metadata=metadata)

    def _require_config(self) -> None:
        if not self.config.base_url:
            raise ValueError("Не задан baseUrl Nextcloud Talk")
        problem = secret_problem(self.config.secret)
        if problem:
            raise ValueError(problem.capitalize())

    def _require_client(self) -> TalkBotClient:
        if self._client is None:
            raise RuntimeError("Клиент Nextcloud Talk не инициализирован")
        return self._client

    async def _start_server(self) -> web.AppRunner:
        app = web.Application()
        path = self.config.listen_path
        app.router.add_post(path, self._handle_webhook)
        app.router.add_get(path + HEALTH_SUFFIX, self._handle_health)

        runner = web.AppRunner(app, access_log=None)
        await runner.setup()
        site = web.TCPSite(
            runner,
            self.config.listen_host,
            self.config.listen_port,
        )
        await site.start()
        return runner

    def _listen_address(self, runner: web.AppRunner) -> str:
        """Фактический адрес прослушивания: при listenPort=0 порт выбирает ОС."""
        addresses = getattr(runner, "addresses", None) or []
        if addresses:
            sock = addresses[0]
            host, port = sock[0], sock[1]
            return f"{host}:{port}"
        return f"{self.config.listen_host}:{self.config.listen_port}"

    async def _shutdown(self) -> None:
        for task in list(self._tasks):
            task.cancel()
        if self._tasks:
            await asyncio.gather(*self._tasks, return_exceptions=True)
        self._tasks.clear()
        self._reasoning.clear()
        if self._runner is not None:
            with contextlib.suppress(Exception):
                await self._runner.cleanup()
            self._runner = None
        if self._client is not None:
            with contextlib.suppress(Exception):
                await self._client.aclose()
            self._client = None
        self.logger.info("Канал Nextcloud Talk остановлен")

    async def _handle_health(self, request: web.Request) -> web.Response:
        return web.Response(text="ok")

    async def _handle_webhook(self, request: web.Request) -> web.Response:
        """Проверить подпись, ответить сразу и обработать сообщение в фоне."""
        payload = await request.read()
        if not verify_webhook(
            self.config.secret,
            random=request.headers.get(RANDOM_HEADER),
            checksum=request.headers.get(SIGNATURE_HEADER),
            payload=payload,
        ):
            self.logger.warning(
                "Отклонён вебхук Nextcloud Talk: неверная подпись (backend={})",
                request.headers.get(BACKEND_HEADER, "?"),
            )
            return web.Response(status=401, text="invalid signature")

        try:
            body = json.loads(payload or b"{}")
        except json.JSONDecodeError:
            self.logger.warning("Вебхук Nextcloud Talk без валидного JSON")
            return web.Response(status=400, text="invalid json")

        activity = parse_activity(body)
        if activity is not None and activity.is_message:
            task = asyncio.create_task(self._dispatch(activity))
            self._tasks.add(task)
            task.add_done_callback(self._tasks.discard)
        return web.Response(status=200, text="ok")

    async def _dispatch(self, activity: ChatActivity) -> None:
        try:
            self._remember_room(activity)
            # Вложение из вебхука и ссылка в тексте — для бота одно и то же:
            # любой вход сводится к списку файлов и одной попытке скачивания.
            attachments = merge(
                from_parameters(activity.parameters),
                from_text(activity.text),
            )
            results = await self._fetch_attachments(attachments)
            text = activity.text.strip()
            if not text:
                text = "\n".join(activity.attachment_notes).strip()
            notes = describe_results(results)
            if notes:
                text = f"{text}\n\n[Вложения]\n{notes}".strip()
            if not text:
                self.logger.debug(
                    "Пропущено пустое сообщение в беседе {}", activity.room_token
                )
                return
            if self.config.allow_rooms and activity.room_token not in self.config.allow_rooms:
                self.logger.debug("Беседа {} не в allowRooms", activity.room_token)
                return
            if not self._should_answer(text, has_attachments=bool(attachments)):
                self.logger.debug(
                    "Сообщение в беседе {} без упоминания бота", activity.room_token
                )
                return
            await self._handle_message(
                sender_id=activity.sender_id,
                chat_id=activity.room_token,
                content=text,
                media=[result.local_path for result in results if result.ok],
                metadata=self._metadata(activity),
                # Беседа Talk адресная: бота явно добавляют в неё приглашением,
                # поэтому незнакомцу уходит pairing-код, а не тишина.
                is_dm=True,
            )
        except asyncio.CancelledError:
            raise
        except Exception:
            self.logger.exception(
                "Ошибка обработки сообщения Nextcloud Talk в беседе {}",
                activity.room_token,
            )

    def _attachment_store(self) -> AttachmentStore:
        media_root = (
            Path(self.config.media_root).expanduser()
            if self.config.media_root
            else Path.home() / ".nanobot" / "media" / "nctalk"
        )
        dav_root = Path(self.config.dav_root).expanduser() if self.config.dav_root else None
        return AttachmentStore(
            media_root=media_root,
            dav_root=dav_root,
            origin=self.config.base_url,
            max_bytes=self.config.max_attachment_bytes,
            timeout=self.config.attachment_timeout,
            keep_days=self.config.attachment_keep_days,
            verify_tls=self.config.verify_tls,
            logger=self.logger,
        )

    async def _fetch_attachments(self, attachments: list[Attachment]) -> list[FetchResult]:
        """Скачать вложения; сбой одного файла не ломает ход."""
        if not attachments:
            return []
        try:
            return await self._attachment_store().fetch_all(attachments)
        except Exception:
            self.logger.exception("Не удалось обработать вложения беседы")
            return [
                FetchResult(attachment=item, reason="внутренняя ошибка скачивания")
                for item in attachments
            ]

    def _remember_room(self, activity: ChatActivity) -> None:
        known = self._room_names.get(activity.room_token)
        if known != activity.room_name:
            self._room_names[activity.room_token] = activity.room_name
            self.logger.info(
                "Беседа {}: «{}», пишет {}",
                activity.room_token,
                activity.room_name,
                activity.actor_name or activity.sender_id,
            )

    def _metadata(self, activity: ChatActivity) -> dict[str, Any]:
        return {
            "message_id": activity.message_id,
            "is_group": True,
            "room_token": activity.room_token,
            "room_name": activity.room_name,
            "sender_name": activity.actor_name,
            "reply_to_id": activity.reply_to_id,
            "thread_id": activity.thread_id,
            "nctalk_kind": activity.kind,
        }

    def _triggers(self) -> list[str]:
        markers = [self.config.display_name] if self.config.display_name else []
        return [*markers, *self.config.mention_names]

    def _should_answer(self, text: str, *, has_attachments: bool = False) -> bool:
        if self.config.group_policy == "open":
            return True
        if has_attachments:
            # Файл без подписи — адресное действие: кинули боту, а не в беседу.
            return True
        return mentions(text, self._triggers())

    def _hint_max_length(self) -> int:
        limit = self.config.tool_hint_max_length
        return UNLIMITED_HINT_LENGTH if limit <= 0 else limit

    def _render_tool_hint(self, event: ProgressEvent, fallback: str) -> str:
        """Пересобрать подсказку о вызове инструмента под длину канала."""
        calls = [
            ToolCallRequest(
                id=str(item.get("call_id") or ""),
                name=str(item.get("name") or ""),
                arguments=item.get("arguments"),
            )
            for item in (event.tool_events or [])
            if item.get("phase", "start") == "start" and item.get("name")
        ]
        if not calls:
            return fallback
        hint = format_tool_hints(calls, max_length=self._hint_max_length())
        return hint or fallback

    async def _send_text(
        self,
        chat_id: str,
        content: str,
        *,
        metadata: dict[str, Any] | None = None,
    ) -> None:
        client = self._require_client()
        reply_to = 0
        if self.config.reply_to_message:
            reply_to = _int_or_zero((metadata or {}).get("message_id"))

        for index, chunk in enumerate(split_message(content, self.config.max_message_chars)):
            await client.send_message(
                chat_id,
                chunk,
                reply_to=reply_to if index == 0 else 0,
            )
        self.logger.info(
            "Ответ отправлен в беседу {} ({} символов)",
            chat_id,
            len(content),
        )


def _int_or_zero(value: Any) -> int:
    try:
        return int(str(value))
    except (TypeError, ValueError):
        return 0


__all__ = ["NcTalkChannel", "NcTalkConfig"]
