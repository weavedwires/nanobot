"""Тесты вложений: разбор ссылок, публичное скачивание, WebDAV-каталог."""

from __future__ import annotations

from pathlib import Path
from typing import Any

import httpx

from ..attachments import (
    Attachment,
    AttachmentStore,
    describe_results,
    from_parameters,
    from_text,
    merge,
)

BASE_URL = "https://nc.example"


def _store(tmp_path: Path, **kwargs: Any) -> AttachmentStore:
    return AttachmentStore(media_root=tmp_path / "media", origin=BASE_URL, **kwargs)


def _file_parameters(**overrides: Any) -> dict[str, Any]:
    payload = {
        "type": "file",
        "id": "4242",
        "name": "смета.pdf",
        "size": "1024",
        "path": "Talk/Дом/смета.pdf",
        "link": f"{BASE_URL}/index.php/s/AbCd1234",
        "mimetype": "application/pdf",
        "preview-available": "yes",
    }
    payload.update(overrides)
    return {"file": payload}


def test_from_parameters_reads_file_object() -> None:
    items = from_parameters(_file_parameters())

    assert len(items) == 1
    item = items[0]
    assert item.name == "смета.pdf"
    assert item.file_id == "4242"
    assert item.size == 1024
    assert item.mimetype == "application/pdf"
    assert item.public_token == "AbCd1234"
    assert item.path == "Talk/Дом/смета.pdf"


def test_from_parameters_ignores_non_file_objects() -> None:
    assert from_parameters({"object": {"type": "geo-location", "name": "точка"}}) == []


def test_from_text_collects_links_without_duplicates() -> None:
    text = (
        "смотри https://nc.example/index.php/s/AbCd1234 и /f/99, "
        "ещё https://nc.example/remote.php/dav/files/emi/Talk/%D0%B4%D0%BE%D0%BA.pdf "
        "и ?fileid=99"
    )
    items = from_text(text)

    assert [item.public_token for item in items if item.public_token] == ["AbCd1234"]
    assert [item.file_id for item in items if item.file_id] == ["99"]
    dav = [item for item in items if item.path]
    assert dav and dav[0].path == "Talk/док.pdf"


def test_merge_keeps_order_and_drops_duplicates() -> None:
    first = [Attachment(name="a", link="/s/Token1")]
    second = [Attachment(name="a", link="/s/Token1"), Attachment(name="b", file_id="7")]

    merged = merge(first, second)

    assert [item.name for item in merged] == ["a", "b"]


def test_public_download_url_builds_from_any_shape(tmp_path: Path) -> None:
    store = _store(tmp_path)

    relative = store._public_download_url(Attachment(name="a", link="/s/AbCd1234"))
    bare = store._public_download_url(Attachment(name="a", link=f"{BASE_URL}/index.php/s/AbCd1234"))
    with_query = store._public_download_url(
        Attachment(name="a", link=f"{BASE_URL}/index.php/s/AbCd1234?path=%2Fx.pdf")
    )
    ready = store._public_download_url(
        Attachment(name="a", link=f"{BASE_URL}/index.php/s/AbCd1234/download")
    )

    assert relative == f"{BASE_URL}/index.php/s/AbCd1234/download"
    assert bare == f"{BASE_URL}/index.php/s/AbCd1234/download"
    assert with_query == f"{BASE_URL}/index.php/s/AbCd1234/download"
    assert ready == f"{BASE_URL}/index.php/s/AbCd1234/download"


async def test_public_link_is_downloaded_and_named(tmp_path: Path) -> None:
    def handler(request: httpx.Request) -> httpx.Response:
        assert request.url.path.endswith("/s/AbCd1234/download")
        return httpx.Response(
            200,
            headers={
                "content-type": "application/pdf",
                "content-disposition": "attachment; filename=\"plan.pdf\"",
            },
            content=b"%PDF-1.4",
        )

    store = _store(tmp_path, transport=httpx.MockTransport(handler))
    results = await store.fetch_all([Attachment(name="", link=f"{BASE_URL}/index.php/s/AbCd1234")])

    assert len(results) == 1 and results[0].ok
    path = Path(results[0].local_path)
    assert path.name == "nctalk_plan.pdf"
    assert path.read_bytes() == b"%PDF-1.4"


async def test_html_page_instead_of_file_is_reported(tmp_path: Path) -> None:
    transport = httpx.MockTransport(
        lambda request: httpx.Response(200, headers={"content-type": "text/html"}, content=b"<html>")
    )
    store = _store(tmp_path, transport=transport)

    results = await store.fetch_all([Attachment(name="a", link="/s/Passw0rd")])

    assert not results[0].ok
    assert "пароль" in results[0].reason


async def test_revoked_link_is_reported(tmp_path: Path) -> None:
    transport = httpx.MockTransport(lambda request: httpx.Response(404))
    store = _store(tmp_path, transport=transport)

    results = await store.fetch_all([Attachment(name="a", link="/s/Gone1234")])

    assert not results[0].ok
    assert "404" not in results[0].reason and "не найдена" in results[0].reason


async def test_webdav_root_copies_private_file(tmp_path: Path) -> None:
    dav = tmp_path / "nextcloud"
    target = dav / "Talk" / "Дом"
    target.mkdir(parents=True)
    (target / "смета.pdf").write_bytes(b"data")

    store = _store(tmp_path, dav_root=dav)
    results = await store.fetch_all([Attachment(name="смета.pdf", path="Talk/Дом/смета.pdf")])

    assert results[0].ok
    assert Path(results[0].local_path).read_bytes() == b"data"
    assert Path(results[0].local_path).name == "nctalk_смета.pdf"


async def test_webdav_root_finds_file_by_name(tmp_path: Path) -> None:
    dav = tmp_path / "nextcloud"
    nested = dav / "shared" / "группа"
    nested.mkdir(parents=True)
    (nested / "отчёт.xlsx").write_bytes(b"xlsx")

    store = _store(tmp_path, dav_root=dav)
    results = await store.fetch_all([Attachment(name="отчёт.xlsx")])

    assert results[0].ok
    assert Path(results[0].local_path).read_bytes() == b"xlsx"


async def test_missing_file_mentions_missing_sharing(tmp_path: Path) -> None:
    dav = tmp_path / "nextcloud"
    dav.mkdir()
    store = _store(tmp_path, dav_root=dav)

    results = await store.fetch_all([Attachment(name="нет.xlsx")])

    assert not results[0].ok
    assert "WebDAV" in results[0].reason


async def test_internal_file_link_asks_for_access(tmp_path: Path) -> None:
    store = _store(tmp_path)

    results = await store.fetch_all([Attachment(name="", file_id="42", link="/f/42")])

    assert not results[0].ok
    assert "нет прав" in results[0].reason


async def test_oversized_file_is_skipped(tmp_path: Path) -> None:
    dav = tmp_path / "nextcloud"
    dav.mkdir()
    (dav / "big.bin").write_bytes(b"0" * 2048)

    store = _store(tmp_path, dav_root=dav, max_bytes=1024)
    results = await store.fetch_all([Attachment(name="big.bin", path="big.bin")])

    assert not results[0].ok
    assert "лимита" in results[0].reason


def test_describe_results_marks_downloaded_and_missing(tmp_path: Path) -> None:
    from ..attachments import FetchResult

    text = describe_results(
        [
            FetchResult(attachment=Attachment(name="a.pdf", mimetype="application/pdf"), local_path="/tmp/a.pdf"),
            FetchResult(attachment=Attachment(name="b.pdf"), reason="нет прав"),
        ]
    )

    assert "скачано" in text and "недоступно (нет прав)" in text


async def test_dispatch_passes_downloaded_attachment_as_media(tmp_path: Path) -> None:
    from ..activity import ChatActivity
    from ..runtime import NcTalkChannel

    def handler(request: httpx.Request) -> httpx.Response:
        return httpx.Response(
            200,
            headers={"content-type": "image/png", "content-disposition": 'filename="photo.png"'},
            content=b"png",
        )

    channel = NcTalkChannel(
        {"baseUrl": BASE_URL, "secret": "s" * 64, "groupPolicy": "mention"},
        bus=None,
    )
    store = AttachmentStore(
        media_root=tmp_path / "media",
        origin=BASE_URL,
        transport=httpx.MockTransport(handler),
    )
    channel._attachment_store = lambda: store  # type: ignore[method-assign]

    seen: list[dict[str, Any]] = []

    async def handle(sender_id: str, chat_id: str, content: str, **kwargs: Any) -> bool:
        seen.append({"content": content, "media": kwargs.get("media")})
        return True

    channel._handle_message = handle  # type: ignore[method-assign]

    await channel._dispatch(
        ChatActivity(
            kind="Create",
            room_token="room1",
            room_name="Лс",
            actor_type="Person",
            actor_id="users/даня",
            actor_name="Даниил",
            message_id="7",
            text="",
            parameters={"file": {"type": "file", "id": "5", "name": "photo.png", "link": "/s/AbCd1234", "mimetype": "image/png"}},
        )
    )

    assert seen and seen[0]["media"]
    assert Path(seen[0]["media"][0]).read_bytes() == b"png"
    assert "скачано" in seen[0]["content"]


async def test_dispatch_reports_missing_access(tmp_path: Path) -> None:
    from ..activity import ChatActivity
    from ..runtime import NcTalkChannel

    channel = NcTalkChannel({"baseUrl": BASE_URL, "secret": "s" * 64}, bus=None)
    channel._attachment_store = lambda: AttachmentStore(  # type: ignore[method-assign]
        media_root=tmp_path / "media", origin=BASE_URL
    )

    seen: list[dict[str, Any]] = []

    async def handle(sender_id: str, chat_id: str, content: str, **kwargs: Any) -> bool:
        seen.append({"content": content, "media": kwargs.get("media")})
        return True

    channel._handle_message = handle  # type: ignore[method-assign]

    await channel._dispatch(
        ChatActivity(
            kind="Create",
            room_token="room1",
            room_name="Лс",
            actor_type="Person",
            actor_id="users/даня",
            actor_name="Даниил",
            message_id="8",
            text="",
            parameters={"file": {"type": "file", "id": "6", "name": "док.pdf"}},
        )
    )

    assert seen and seen[0]["media"] == []
    assert "недоступно" in seen[0]["content"]
