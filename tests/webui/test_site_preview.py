from __future__ import annotations

import json

import aiohttp
import pytest
from aiohttp import web

from nanobot.webui.site_preview import SitePreviewServer, SitePreviewSettings, parse_target


@pytest.fixture
async def target():
    async def page(request: web.Request) -> web.Response:
        response = web.Response(text=f"host={request.headers.get('Host')}")
        response.headers.add("Set-Cookie", "sid=1; Domain=127.0.0.1; Path=/")
        response.headers.add("Set-Cookie", "sst=forged; Path=/")
        return response

    app = web.Application()
    app.router.add_get("/", page)
    app.router.add_get("/deep/path", page)
    runner = web.AppRunner(app, access_log=None)
    await runner.setup()
    site = web.TCPSite(runner, "127.0.0.1", 0)
    await site.start()
    port = site._server.sockets[0].getsockname()[1]  # type: ignore[union-attr]
    yield f"127.0.0.1:{port}"
    await runner.cleanup()


@pytest.fixture
async def preview(tmp_path):
    server = SitePreviewServer(SitePreviewSettings(host="127.0.0.1", port=0), tmp_path / "state.json")
    await server.start()
    yield server
    await server.stop()


def test_parse_target_rejects_garbage():
    assert parse_target("127.0.0.1:4317") == ("127.0.0.1", 4317)
    for value in ("", "host", "host:", "host:abc", "host:0", "host:70000"):
        with pytest.raises(ValueError):
            parse_target(value)


def test_origin_follows_configuration():
    assert SitePreviewSettings(port=4317).origin() == "http://127.0.0.1:4317"
    assert SitePreviewSettings(public_origin="https://s.example/").origin() == "https://s.example"


def test_state_survives_a_restart(tmp_path):
    settings = SitePreviewSettings()
    first = SitePreviewServer(settings, tmp_path / "state.json")
    url = first.open("127.0.0.1:4317")
    assert "?t=" in url
    second = SitePreviewServer(settings, tmp_path / "state.json")
    second._load()
    assert second.target == "127.0.0.1:4317"
    assert second.url() == url
    assert json.loads((tmp_path / "state.json").read_text())["token"]
    assert (tmp_path / "state.json").stat().st_mode & 0o777 == 0o600


def test_close_drops_the_token(tmp_path):
    server = SitePreviewServer(SitePreviewSettings(), tmp_path / "state.json")
    url = server.open("127.0.0.1:4317")
    token = url.rsplit("?t=", 1)[1]
    server.close()
    assert server.url() == ""
    assert server.authorized(_fake_request(query=token)) is False


class _fake_request:
    def __init__(self, query: str = "", cookie: str = "") -> None:
        self.query = {"t": query} if query else {}
        self.cookies = {"sst": cookie} if cookie else {}


async def test_request_without_a_token_never_reaches_the_target(preview, target):
    preview.open(target)
    session = aiohttp.ClientSession()
    try:
        async with session.get(f"{preview.origin()}/") as response:
            assert response.status == 403
    finally:
        await session.close()


async def test_token_becomes_a_cookie_and_the_target_sees_its_own_host(preview, target):
    url = preview.open(target)
    session = aiohttp.ClientSession()
    try:
        async with session.get(url, allow_redirects=False) as first:
            assert first.status == 302
            cookie = first.headers["Set-Cookie"]
            assert "sst=" in cookie and "HttpOnly" in cookie and "Secure" not in cookie
        session.cookie_jar.update_cookies({"sst": url.rsplit("t=", 1)[1]})
        async with session.get(f"{preview.origin()}/deep/path") as second:
            assert second.status == 200
            body = await second.text()
            assert f"host={target}" in body
            cookies = second.headers.getall("Set-Cookie", [])
            assert not any("Domain=" in item for item in cookies)
            assert not any(item.startswith("sst=") for item in cookies)
    finally:
        await session.close()


async def test_closing_the_site_locks_the_cookie_out(preview, target):
    url = preview.open(target)
    token = url.rsplit("t=", 1)[1]
    session = aiohttp.ClientSession()
    try:
        session.cookie_jar.update_cookies({"sst": token})
        preview.close()
        async with session.get(f"{preview.origin()}/") as response:
            assert response.status == 403
    finally:
        await session.close()


async def test_unreachable_target_is_a_bad_gateway(tmp_path):
    server = SitePreviewServer(SitePreviewSettings(), tmp_path / "state.json")
    await server.start()
    try:
        url = server.open("127.0.0.1:9")
        token = url.rsplit("t=", 1)[1]
        session = aiohttp.ClientSession()
        try:
            session.cookie_jar.update_cookies({"sst": token})
            async with session.get(f"{server.origin()}/") as response:
                assert response.status == 502
        finally:
            await session.close()
    finally:
        await server.stop()


async def test_compressed_target_body_arrives_readable(tmp_path):
    import gzip

    async def gzipped(request: web.Request) -> web.Response:
        payload = gzip.compress("страница цели".encode())
        return web.Response(body=payload, headers={"Content-Encoding": "gzip"})

    app = web.Application()
    app.router.add_get("/", gzipped)
    runner = web.AppRunner(app, access_log=None)
    await runner.setup()
    site = web.TCPSite(runner, "127.0.0.1", 0)
    await site.start()
    port = site._server.sockets[0].getsockname()[1]  # type: ignore[union-attr]

    server = SitePreviewServer(SitePreviewSettings(), tmp_path / "state.json")
    await server.start()
    try:
        token = server.open(f"127.0.0.1:{port}").rsplit("t=", 1)[1]
        session = aiohttp.ClientSession(auto_decompress=False)
        try:
            session.cookie_jar.update_cookies({"sst": token})
            async with session.get(f"{server.origin()}/") as response:
                assert response.headers.get("Content-Encoding") is None
                body = await response.read()
                assert body == "страница цели".encode()
        finally:
            await session.close()
    finally:
        await server.stop()
        await runner.cleanup()
