"""Вложения беседы Nextcloud Talk: ссылки, файлы чата и WebDAV-каталог.

Для бота ссылка и прямой шаринг — одно и то же: любой вход сводится к
``Attachment`` и дальше к локальному файлу. Порядок попыток:

* публичная ссылка ``/s/<token>`` — качается без учётных данных, отказ
  означает пароль или истёкшую ссылку;
* путь ``/remote.php/dav/files/<user>/<path>`` — ищется в локальном
  WebDAV-каталоге (``davRoot``), файл копируется в медиатеку канала;
* внутренняя ссылка ``/f/<fileid>`` и файл из вебхука без публичной ссылки —
  то, что не расшарено боту: отдаём причину, чтобы он сказал об этом в чат.
"""

from __future__ import annotations

import re
import shutil
import time
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any, Iterable
from urllib.parse import unquote, urlsplit

import httpx

# Файл беседы Talk всегда приходит в параметре с этим ключом; ``object`` —
# общий rich object, файлом он считается только по явному ``type``.
FILE_KEYS = ("file", "object")

PUBLIC_LINK_RE = re.compile(r"/s/([A-Za-z0-9]{4,})")
FILE_LINK_RE = re.compile(r"/f/(\d+)")
DAV_PATH_RE = re.compile(r"/remote\.php/dav/files/[^/\s?#]+/([^\s?#]+)")
FILE_ID_QUERY_RE = re.compile(r"[?&]fileid=(\d+)")

HTML_TYPES = ("text/html", "application/xhtml+xml")
SEARCH_LIMIT = 20_000


@dataclass(slots=True)
class Attachment:
    """Одно вложение сообщения в том виде, в каком его отдал Talk."""

    name: str
    link: str = ""
    file_id: str = ""
    mimetype: str = ""
    size: int = 0
    path: str = ""

    @property
    def public_token(self) -> str:
        match = PUBLIC_LINK_RE.search(self.link)
        return match.group(1) if match else ""

    @property
    def is_image(self) -> bool:
        return self.mimetype.startswith("image/") or Path(self.name).suffix.lower() in {
            ".png",
            ".jpg",
            ".jpeg",
            ".webp",
            ".gif",
            ".heic",
        }

    def describe(self) -> str:
        parts = [self.name or "файл"]
        if self.mimetype:
            parts.append(self.mimetype)
        if self.size:
            parts.append(f"{self.size / 1048576:.1f} МБ")
        return ", ".join(parts)


@dataclass(slots=True)
class FetchResult:
    """Итог попытки получить вложение: путь либо причина отказа."""

    attachment: Attachment
    local_path: str = ""
    reason: str = ""

    @property
    def ok(self) -> bool:
        return bool(self.local_path)


def from_parameters(parameters: dict[str, Any]) -> list[Attachment]:
    """Достать файлы из ``parameters`` сообщения (rich object ``file``)."""
    found: list[Attachment] = []
    for key in FILE_KEYS:
        value = parameters.get(key)
        if not isinstance(value, dict):
            continue
        if key == "object" and str(value.get("type") or "") != "file":
            continue
        if key == "file" and value.get("type") not in (None, "file"):
            continue
        name = str(value.get("name") or value.get("id") or "").strip()
        if not name:
            continue
        try:
            size = int(str(value.get("size") or 0))
        except ValueError:
            size = 0
        found.append(
            Attachment(
                name=name,
                link=str(value.get("link") or ""),
                file_id=str(value.get("id") or ""),
                mimetype=str(value.get("mimetype") or ""),
                size=size,
                path=str(value.get("path") or ""),
            )
        )
    return found


def from_text(text: str) -> list[Attachment]:
    """Найти в тексте ссылки на файлы Nextcloud."""
    found: list[Attachment] = []
    seen: set[str] = set()

    for match in PUBLIC_LINK_RE.finditer(text):
        token = match.group(1)
        if token in seen:
            continue
        seen.add(token)
        found.append(Attachment(name="", link=f"/s/{token}"))

    for match in FILE_LINK_RE.finditer(text):
        file_id = match.group(1)
        if f"id:{file_id}" in seen:
            continue
        seen.add(f"id:{file_id}")
        found.append(Attachment(name="", file_id=file_id, link=f"/f/{file_id}"))

    for match in DAV_PATH_RE.finditer(text):
        path = unquote(match.group(1))
        if f"dav:{path}" in seen:
            continue
        seen.add(f"dav:{path}")
        found.append(Attachment(name=Path(path).name, path=path))

    for match in FILE_ID_QUERY_RE.finditer(text):
        file_id = match.group(1)
        if f"id:{file_id}" in seen:
            continue
        seen.add(f"id:{file_id}")
        found.append(Attachment(name="", file_id=file_id, link=f"/f/{file_id}"))

    return found


def merge(*groups: Iterable[Attachment]) -> list[Attachment]:
    """Слить вложения, не теряя порядок и не дублируя одинаковые."""
    merged: list[Attachment] = []
    seen: set[tuple[str, str, str]] = set()
    for group in groups:
        for item in group:
            key = (item.link, item.file_id, item.path)
            if key in seen:
                continue
            seen.add(key)
            merged.append(item)
    return merged


@dataclass(slots=True)
class AttachmentStore:
    """Скачать вложения в медиатеку канала и назвать причины отказов."""

    media_root: Path
    dav_root: Path | None = None
    origin: str = ""
    max_bytes: int = 25 * 1024 * 1024
    timeout: float = 30.0
    keep_days: int = 7
    verify_tls: bool = True
    logger: Any = field(default=None)
    transport: httpx.AsyncBaseTransport | None = None

    def _log(self, level: str, message: str, *args: Any) -> None:
        if self.logger is not None:
            getattr(self.logger, level)(message, *args)

    async def fetch_all(self, attachments: list[Attachment]) -> list[FetchResult]:
        if not attachments:
            return []
        self.prune()
        results: list[FetchResult] = []
        async with httpx.AsyncClient(
            verify=self.verify_tls,
            follow_redirects=True,
            timeout=httpx.Timeout(self.timeout),
            transport=self.transport,
            headers={"User-Agent": "nanobot-nctalk/1.0"},
        ) as client:
            for item in attachments:
                results.append(await self._fetch_one(client, item))
        return results

    async def _fetch_one(self, client: httpx.AsyncClient, item: Attachment) -> FetchResult:
        if item.public_token:
            return await self._fetch_public(client, item)

        dav_reason = ""
        if self.dav_root is not None and (item.path or item.name):
            local = self._from_dav_root(item)
            if local is not None:
                if local.ok:
                    return local
                dav_reason = local.reason

        if item.file_id:
            reason = (
                f"внутренняя ссылка /f/{item.file_id}: у меня нет прав на этот файл — "
                "нужен шаринг на аккаунт бота или доступ группе"
            )
            return FetchResult(
                attachment=item,
                reason=f"{reason} ({dav_reason})" if dav_reason else reason,
            )
        if dav_reason:
            return FetchResult(attachment=item, reason=dav_reason)
        return FetchResult(
            attachment=item,
            reason="файл не расшарен боту: нет ни публичной ссылки, ни доступа к WebDAV",
        )

    def _from_dav_root(self, item: Attachment) -> FetchResult | None:
        root = self.dav_root
        if root is None or not root.is_dir():
            return None
        candidate = (root / item.path.lstrip("/")).resolve()
        if root.resolve() not in candidate.parents and candidate != root.resolve():
            return FetchResult(attachment=item, reason="путь вне WebDAV-каталога")
        if candidate.is_file():
            return self._copy_local(item, candidate)
        if item.name:
            matches = self._search(root, item.name)
            if matches:
                if len(matches) > 1:
                    self._log("info", "Файл {} найден {} раз, беру первый", item.name, len(matches))
                return self._copy_local(item, matches[0])
        return FetchResult(
            attachment=item,
            reason=(
                f"файла «{item.name or item.path}» нет в WebDAV-каталоге бота — "
                "шаринг не выдан или папка не смонтирована"
            ),
        )

    def _search(self, root: Path, name: str) -> list[Path]:
        found: list[Path] = []
        visited = 0
        for path in root.rglob(name):
            visited += 1
            if path.is_file():
                found.append(path)
                if len(found) >= 2:
                    break
            if visited > SEARCH_LIMIT:
                break
        return found

    def _copy_local(self, item: Attachment, source: Path) -> FetchResult:
        try:
            size = source.stat().st_size
        except OSError as exc:
            return FetchResult(attachment=item, reason=f"не читается файл в WebDAV: {exc}")
        if self.max_bytes and size > self.max_bytes:
            return FetchResult(
                attachment=item,
                reason=f"файл больше лимита ({size / 1048576:.1f} МБ > {self.max_bytes / 1048576:.0f} МБ)",
            )
        self.media_root.mkdir(parents=True, exist_ok=True)
        target = self.media_root / self._file_name(item, source.name)
        try:
            shutil.copy2(source, target)
        except OSError as exc:
            return FetchResult(attachment=item, reason=f"не удалось скопировать файл: {exc}")
        item.size = size
        self._log("info", "Вложение {} взято из WebDAV", target.name)
        return FetchResult(attachment=item, local_path=str(target))

    async def _fetch_public(self, client: httpx.AsyncClient, item: Attachment) -> FetchResult:
        url = self._public_download_url(item)
        try:
            response = await client.get(url)
        except httpx.HTTPError as exc:
            return FetchResult(attachment=item, reason=f"ссылка не открылась: {exc.__class__.__name__}")
        if response.status_code in (401, 403):
            return FetchResult(attachment=item, reason="ссылка защищена паролем или доступ запрещён")
        if response.status_code == 404:
            return FetchResult(attachment=item, reason="ссылка не найдена или уже отозвана")
        if response.status_code != httpx.codes.OK:
            return FetchResult(attachment=item, reason=f"Nextcloud ответил {response.status_code}")
        content_type = (response.headers.get("content-type") or "").split(";")[0].strip().lower()
        if content_type in HTML_TYPES:
            return FetchResult(attachment=item, reason="ссылка ведёт на страницу, а не на файл (нужен пароль)")
        if self.max_bytes and len(response.content) > self.max_bytes:
            return FetchResult(
                attachment=item,
                reason=f"файл больше лимита ({len(response.content) / 1048576:.1f} МБ)",
            )
        name = self._name_from_headers(response, item)
        self.media_root.mkdir(parents=True, exist_ok=True)
        target = self.media_root / self._file_name(item, name)
        target.write_bytes(response.content)
        item.size = len(response.content)
        self._log("info", "Вложение {} скачано по публичной ссылке", target.name)
        return FetchResult(attachment=item, local_path=str(target))

    def _public_download_url(self, item: Attachment) -> str:
        origin = self.origin.rstrip("/")
        token = item.public_token
        if item.link.startswith(("http://", "https://")):
            parsed = urlsplit(item.link)
            base = f"{parsed.scheme}://{parsed.netloc}"
            path = parsed.path.rstrip("/")
            if path.endswith("/download"):
                return item.link
            token_path = f"/s/{token}"
            if path.endswith(token_path):
                return f"{base}{path}/download"
            return f"{base}{token_path}/download"
        return f"{origin}/index.php/s/{token}/download"

    def _file_name(self, item: Attachment, name: str) -> str:
        stem = Path(name or item.name or "file").name
        suffix = Path(stem).suffix
        if not suffix and item.mimetype:
            suffix = {
                "image/jpeg": ".jpg",
                "image/png": ".png",
                "application/pdf": ".pdf",
                "audio/ogg": ".ogg",
                "audio/mpeg": ".mp3",
                "text/plain": ".txt",
            }.get(item.mimetype, "")
            stem += suffix
        prefix = f"nctalk_{item.file_id}" if item.file_id else "nctalk"
        return f"{prefix}_{stem}" if stem else prefix

    def _name_from_headers(self, response: httpx.Response, item: Attachment) -> str:
        disposition = response.headers.get("content-disposition") or ""
        match = re.search(r"filename\*=UTF-8''([^;]+)", disposition, re.IGNORECASE)
        if match:
            return unquote(match.group(1))
        match = re.search(r'filename="?([^";]+)"?', disposition, re.IGNORECASE)
        if match:
            return match.group(1)
        return item.name or Path(unquote(urlsplit(str(response.url)).path)).name

    def prune(self) -> int:
        """Удалить скачанное раньше срока хранения."""
        if not self.keep_days or not self.media_root.is_dir():
            return 0
        deadline = time.time() - self.keep_days * 86400
        removed = 0
        for path in self.media_root.glob("nctalk*"):
            try:
                if path.is_file() and path.stat().st_mtime < deadline:
                    path.unlink()
                    removed += 1
            except OSError:
                continue
        return removed


def describe_results(results: list[FetchResult]) -> str:
    """Текстовая пометка о вложениях для модели."""
    lines: list[str] = []
    for result in results:
        item = result.attachment
        if result.ok:
            lines.append(f"- {item.describe()}: скачано, см. медиавложение")
        else:
            lines.append(f"- {item.describe()}: недоступно ({result.reason})")
    return "\n".join(lines)


__all__ = [
    "Attachment",
    "AttachmentStore",
    "FetchResult",
    "describe_results",
    "from_parameters",
    "from_text",
    "merge",
]
