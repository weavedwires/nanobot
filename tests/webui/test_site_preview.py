from __future__ import annotations

import json
import os
from urllib.parse import parse_qsl, urlsplit

import aiohttp
import pytest
from aiohttp import web

from nanobot.webui.site_preview import (
    TOKEN_HEADER,
    TOKEN_PARAM,
    SitePreviewServer,
    SitePreviewSettings,
    parse_target,
    split_target,
)


@pytest.fixture
async def target():
    async def page(request: web.Request) -> web.Response:
        response = web.Response(text=f"host={request.headers.get('Host')}")
        response.headers.add("Set-Cookie", "sid=1; Domain=127.0.0.1; Path=/")
        response.headers.add("Set-Cookie", "nanobot_token=forged; Path=/")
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
    assert parse_target("127.0.0.1:4317") == ("http", "127.0.0.1", 4317)
    assert parse_target("https://127.0.0.1:7667/") == ("https", "127.0.0.1", 7667)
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
    assert "nanobot_token=" in url
    second = SitePreviewServer(settings, tmp_path / "state.json")
    second._load()
    assert second.target == "http://127.0.0.1:4317"
    assert second.url() == url
    assert json.loads((tmp_path / "state.json").read_text())["token"]
    if os.name == "posix":
        assert (tmp_path / "state.json").stat().st_mode & 0o777 == 0o600


def test_open_keeps_the_page_and_the_sites_own_token(tmp_path):
    settings = SitePreviewSettings(port=4317, public_origin="https://s.example")
    server = SitePreviewServer(settings, tmp_path / "state.json")
    url = server.open("http://127.0.0.1:4321/m/netfix-dpi?t=viewer-token")
    assert url.startswith("https://s.example/m/netfix-dpi?")
    assert "t=viewer-token" in url
    assert f"{TOKEN_PARAM}=" in url
    assert server.target == "http://127.0.0.1:4321"

    second = SitePreviewServer(settings, tmp_path / "state.json")
    second._load()
    assert second.url() == url


def test_a_target_may_name_its_page_and_keep_its_token():
    assert split_target("127.0.0.1:4317/m/x?t=1&b=2") == (
        "http", "127.0.0.1", 4317, "/m/x", "t=1&b=2",
    )
    assert split_target("https://127.0.0.1:7667/map#frag") == ("https", "127.0.0.1", 7667, "/map", "")


def test_close_drops_the_token(tmp_path):
    server = SitePreviewServer(SitePreviewSettings(port=0), tmp_path / "state.json")
    url = server.open("127.0.0.1:4317")
    token = url.rsplit("nanobot_token=", 1)[1]
    server.close()
    assert server.url() == ""
    assert server.authorized(FakeRequest(query=token)) is False


class FakeRequest:
    def __init__(self, query: str = "", cookie: str = "") -> None:
        self.query = {"nanobot_token": query} if query else {}
        self.cookies = {"nanobot_token": cookie} if cookie else {}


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
            assert first.status == 200
            cookies = first.headers.getall("Set-Cookie", [])
            ours = next(item for item in cookies if item.startswith("nanobot_token="))
            assert "HttpOnly" in ours and "Secure" not in ours
            assert f"host={target}" in await first.text()
        session.cookie_jar.update_cookies({"nanobot_token": url.rsplit("nanobot_token=", 1)[1]})
        async with session.get(f"{preview.origin()}/deep/path") as second:
            assert second.status == 200
            body = await second.text()
            assert f"host={target}" in body
            cookies = second.headers.getall("Set-Cookie", [])
            assert not any("Domain=" in item for item in cookies)
            assert not any(item.startswith("nanobot_token=") for item in cookies)
    finally:
        await session.close()


async def test_closing_the_site_locks_the_cookie_out(preview, target):
    url = preview.open(target)
    token = url.rsplit("nanobot_token=", 1)[1]
    session = aiohttp.ClientSession()
    try:
        session.cookie_jar.update_cookies({"nanobot_token": token})
        preview.close()
        async with session.get(f"{preview.origin()}/") as response:
            assert response.status == 403
    finally:
        await session.close()


async def test_unreachable_target_is_a_bad_gateway(tmp_path):
    server = SitePreviewServer(SitePreviewSettings(port=0), tmp_path / "state.json")
    await server.start()
    try:
        url = server.open("127.0.0.1:9")
        token = url.rsplit("nanobot_token=", 1)[1]
        session = aiohttp.ClientSession()
        try:
            session.cookie_jar.update_cookies({"nanobot_token": token})
            async with session.get(f"{server.origin()}/") as response:
                assert response.status == 502
        finally:
            await session.close()
    finally:
        await server.stop()


async def test_a_compressed_body_arrives_exactly_as_it_left(tmp_path):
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

    server = SitePreviewServer(SitePreviewSettings(port=0), tmp_path / "state.json")
    await server.start()
    try:
        token = server.open(f"127.0.0.1:{port}").rsplit("nanobot_token=", 1)[1]
        session = aiohttp.ClientSession(auto_decompress=False)
        try:
            session.cookie_jar.update_cookies({"nanobot_token": token})
            async with session.get(f"{server.origin()}/") as response:
                assert response.headers.get("Content-Encoding") == "gzip"
                assert gzip.decompress(await response.read()) == "страница цели".encode()
        finally:
            await session.close()
    finally:
        await server.stop()
        await runner.cleanup()


async def test_target_may_speak_tls_and_absolute_redirects_stay_home(tmp_path, target):
    server = SitePreviewServer(SitePreviewSettings(port=0), tmp_path / "state.json")
    server.open(f"http://{target}")
    token = server.url().rsplit("nanobot_token=", 1)[1]
    _scheme, host, port = site_preview_parse(target)
    assert server._rewrite_location_header("Location", f"http://{target}/home?x=1") == "/home?x=1"
    assert server._rewrite_location_header("Location", "https://example.com/x") == "https://example.com/x"
    assert server._rewrite_location_header("Refresh", f"0; url=http://{target}/deep") == "0; url=/deep"
    assert server._upstream_url(_request(f"{server.origin()}/")) == f"http://{target}/"
    server.close()
    assert token


def site_preview_parse(value):
    from nanobot.webui.site_preview import parse_target
    return parse_target(value)


def _request(url):
    from unittest.mock import MagicMock

    import yarl
    request = MagicMock()
    parsed = yarl.URL(url)
    request.path = parsed.path or "/"
    request.query_string = parsed.query_string
    return request


def test_target_cookies_travel_but_the_gate_cookie_does_not(tmp_path):
    server = SitePreviewServer(SitePreviewSettings(port=0), tmp_path / "state.json")
    server.open("https://127.0.0.1:7667")

    class _Request:
        headers = {"Cookie": "nanobot_token=secret; I2PSESSIONID=abc", "Host": "s.d.agent.wwire.su",
                   "Accept": "*/*"}

        def headers_getall(self):
            return [self.headers["Cookie"]]

    request = _Request()
    request.headers = _FakeHeaders(request.headers)
    headers = server._request_headers(request)
    assert headers["Cookie"] == "I2PSESSIONID=abc"
    assert headers["Host"] == "127.0.0.1:7667"
    assert "nanobot_token" not in headers["Cookie"]


class _FakeHeaders(dict):
    def getall(self, name, default=None):
        value = self.get(name)
        return [value] if value is not None else (default or [])

    def items(self):
        return dict.items(self)


async def test_framing_headers_of_the_target_are_replaced(tmp_path):
    async def framed(request: web.Request) -> web.Response:
        return web.Response(
            text="<html>ok</html>",
            headers={"X-Frame-Options": "DENY", "Content-Security-Policy": "frame-ancestors 'none'"},
        )

    app = web.Application()
    app.router.add_get("/", framed)
    runner = web.AppRunner(app, access_log=None)
    await runner.setup()
    site = web.TCPSite(runner, "127.0.0.1", 0)
    await site.start()
    port = site._server.sockets[0].getsockname()[1]  # type: ignore[union-attr]

    server = SitePreviewServer(
        SitePreviewSettings(port=0, frame_ancestors=("https://d.agent.wwire.su",)), tmp_path / "state.json",
    )
    await server.start()
    try:
        token = server.open(f"127.0.0.1:{port}").rsplit("nanobot_token=", 1)[1]
        session = aiohttp.ClientSession()
        try:
            session.cookie_jar.update_cookies({"nanobot_token": token})
            async with session.get(f"{server.origin()}/") as response:
                assert response.status == 200
                assert response.headers.get("X-Frame-Options") is None
                assert response.headers["Content-Security-Policy"] == "frame-ancestors https://d.agent.wwire.su"
        finally:
            await session.close()
    finally:
        await server.stop()
        await runner.cleanup()


async def test_the_target_never_sees_our_gate_token(tmp_path):
    seen: dict[str, str] = {}

    async def echo(request: web.Request) -> web.Response:
        seen["query"] = request.query_string
        seen["origin"] = request.headers.get("Origin", "")
        seen["referer"] = request.headers.get("Referer", "")
        return web.Response(text="ok")

    app = web.Application()
    app.router.add_get("/m/x", echo)
    runner = web.AppRunner(app, access_log=None)
    await runner.setup()
    site = web.TCPSite(runner, "127.0.0.1", 0)
    await site.start()
    port = site._server.sockets[0].getsockname()[1]  # type: ignore[union-attr]

    server = SitePreviewServer(SitePreviewSettings(port=0), tmp_path / "state.json")
    await server.start()
    try:
        token = dict(parse_qsl(urlsplit(
            server.open(f"http://127.0.0.1:{port}/m/x?t=viewer-token"),
        ).query))[TOKEN_PARAM]
        session = aiohttp.ClientSession()
        try:
            async with session.get(
                f"{server.origin()}/m/x?nanobot_token={token}&t=viewer-token",
                headers={"Origin": "https://chat.example", "Referer": "https://chat.example/page"},
            ) as response:
                assert response.status == 200
        finally:
            await session.close()
        assert seen["query"] == "t=viewer-token"
        assert seen["origin"] == f"http://127.0.0.1:{port}"
        assert seen["referer"] == f"http://127.0.0.1:{port}/page"
    finally:
        await server.stop()
        await runner.cleanup()


async def test_the_token_may_travel_in_a_header_instead(tmp_path):
    seen: dict[str, str] = {}

    async def echo(request: web.Request) -> web.Response:
        seen["header"] = request.headers.get("Nanobot-Token", "")
        return web.Response(text="ok")

    app = web.Application()
    app.router.add_get("/", echo)
    runner = web.AppRunner(app, access_log=None)
    await runner.setup()
    site = web.TCPSite(runner, "127.0.0.1", 0)
    await site.start()
    port = site._server.sockets[0].getsockname()[1]  # type: ignore[union-attr]

    server = SitePreviewServer(SitePreviewSettings(port=0), tmp_path / "state.json")
    await server.start()
    try:
        token = dict(parse_qsl(urlsplit(server.open(f"127.0.0.1:{port}")).query))[TOKEN_PARAM]
        session = aiohttp.ClientSession()
        try:
            async with session.get(
                f"{server.origin()}/", headers={TOKEN_HEADER: token},
            ) as response:
                assert response.status == 200
                assert not response.cookies
        finally:
            await session.close()
        assert seen["header"] == ""
    finally:
        await server.stop()
        await runner.cleanup()


async def test_a_bare_t_parameter_is_not_a_key(tmp_path):
    async def page(request: web.Request) -> web.Response:
        return web.Response(text="reached")

    app = web.Application()
    app.router.add_get("/", page)
    runner = web.AppRunner(app, access_log=None)
    await runner.setup()
    site = web.TCPSite(runner, "127.0.0.1", 0)
    await site.start()
    port = site._server.sockets[0].getsockname()[1]  # type: ignore[union-attr]

    server = SitePreviewServer(SitePreviewSettings(port=0), tmp_path / "state.json")
    await server.start()
    try:
        token = dict(parse_qsl(urlsplit(server.open(f"127.0.0.1:{port}")).query))[TOKEN_PARAM]
        session = aiohttp.ClientSession()
        try:
            async with session.get(f"{server.origin()}/?t={token}") as response:
                assert response.status == 403
        finally:
            await session.close()
    finally:
        await server.stop()
        await runner.cleanup()


async def test_the_targets_policy_survives_except_frame_ancestors(tmp_path):
    async def page(request: web.Request) -> web.Response:
        return web.Response(
            text="<html>ok</html>",
            headers={
                "Content-Security-Policy": "default-src 'self'; connect-src 'self' ws://127.0.0.1:*; frame-ancestors 'none'",
            },
        )

    app = web.Application()
    app.router.add_get("/", page)
    runner = web.AppRunner(app, access_log=None)
    await runner.setup()
    site = web.TCPSite(runner, "127.0.0.1", 0)
    await site.start()
    port = site._server.sockets[0].getsockname()[1]  # type: ignore[union-attr]

    server = SitePreviewServer(
        SitePreviewSettings(port=0, frame_ancestors=("https://d.agent.wwire.su",)), tmp_path / "state.json",
    )
    await server.start()
    try:
        token = server.open(f"127.0.0.1:{port}").rsplit("nanobot_token=", 1)[1]
        session = aiohttp.ClientSession()
        try:
            session.cookie_jar.update_cookies({"nanobot_token": token})
            async with session.get(f"{server.origin()}/") as response:
                policy = response.headers["Content-Security-Policy"]
        finally:
            await session.close()
        assert "default-src 'self'" in policy
        assert "connect-src 'self' ws://127.0.0.1:*" in policy
        assert "frame-ancestors https://d.agent.wwire.su" in policy
        assert "frame-ancestors 'none'" not in policy
    finally:
        await server.stop()
        await runner.cleanup()


async def test_gate_token_keeps_the_site_path_and_query(preview, target):
    preview.open(target)
    token = preview.url().rsplit("nanobot_token=", 1)[1]
    session = aiohttp.ClientSession()
    try:
        async with session.get(
            f"{preview.origin()}/deep/path?nanobot_token={token}&t=site-own-token", allow_redirects=False,
        ) as response:
            assert response.status == 200
            assert "Location" not in response.headers
            assert any(item.startswith("nanobot_token=") for item in response.headers.getall("Set-Cookie", []))
    finally:
        await session.close()


async def test_the_site_keeps_its_own_t_token(preview, target):
    preview.open(target)
    gate = preview.url().rsplit("nanobot_token=", 1)[1]
    session = aiohttp.ClientSession()
    try:
        session.cookie_jar.update_cookies({"nanobot_token": gate})
        async with session.get(
            f"{preview.origin()}/deep/path?t=site-own-token", allow_redirects=False,
        ) as response:
            assert response.status == 200
            assert "Location" not in response.headers
    finally:
        await session.close()


async def test_a_bad_gate_token_never_reaches_the_target(preview, target):
    preview.open(target)
    session = aiohttp.ClientSession()
    try:
        async with session.get(f"{preview.origin()}/m/map-id?nanobot_token=wrong", allow_redirects=False) as response:
            assert response.status == 403
    finally:
        await session.close()


async def test_redirects_are_resolved_by_the_relay(tmp_path):
    async def landing(request: web.Request) -> web.Response:
        return web.Response(text="final page")

    landing_app = web.Application()
    landing_app.router.add_get("/home", landing)
    landing_runner = web.AppRunner(landing_app, access_log=None)
    await landing_runner.setup()
    landing_site = web.TCPSite(landing_runner, "127.0.0.1", 0)
    await landing_site.start()
    landing_port = landing_site._server.sockets[0].getsockname()[1]  # type: ignore[union-attr]

    async def start(request: web.Request) -> web.Response:
        raise web.HTTPFound(f"http://127.0.0.1:{landing_port}/home")

    start_app = web.Application()
    start_app.router.add_get("/", start)
    start_runner = web.AppRunner(start_app, access_log=None)
    await start_runner.setup()
    start_site = web.TCPSite(start_runner, "127.0.0.1", 0)
    await start_site.start()
    start_port = start_site._server.sockets[0].getsockname()[1]  # type: ignore[union-attr]

    server = SitePreviewServer(SitePreviewSettings(port=0), tmp_path / "state.json")
    await server.start()
    try:
        token = server.open(f"127.0.0.1:{start_port}").rsplit("nanobot_token=", 1)[1]
        session = aiohttp.ClientSession()
        try:
            session.cookie_jar.update_cookies({"nanobot_token": token})
            async with session.get(f"{server.origin()}/", allow_redirects=False) as response:
                assert response.status == 200
                assert "Location" not in response.headers
                assert await response.text() == "final page"
        finally:
            await session.close()
    finally:
        await server.stop()
        await start_runner.cleanup()
        await landing_runner.cleanup()


def test_gate_cookie_is_samesite_none_when_served_over_https(tmp_path):
    server = SitePreviewServer(SitePreviewSettings(secure_cookies=True), tmp_path / "state.json")
    server._token = "tok"
    header = server._cookie_header()
    assert "SameSite=None" in header
    assert "Secure" in header


def test_gate_cookie_is_lax_on_plain_loopback(tmp_path):
    server = SitePreviewServer(SitePreviewSettings(secure_cookies=False), tmp_path / "state.json")
    server._token = "tok"
    header = server._cookie_header()
    assert "SameSite=Lax" in header
    assert "Secure" not in header
