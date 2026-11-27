"""Serve one local service to the WebUI on its own origin.

The chat shows an embedded site as an iframe, and an iframe needs an origin of
its own: put the service on the WebUI origin and its JavaScript would reach the
WebUI's own API and storage. This server therefore listens on a separate port
(configurable, next to the WebUI port) and proxies to exactly one local target
at a time.

It needs no reverse proxy and no external daemon: on a workstation the bot
serves it on ``127.0.0.1:<port>`` and the link is ``http://127.0.0.1:<port>``;
behind nginx the public origin is configured instead and nginx only forwards.

Every request is gated on a token: the first hit carries ``?t=``, which this
server trades for an HttpOnly cookie and then redirects, so later requests,
subresources and the WebSocket handshake carry the cookie instead of the URL.
Closing the site drops the token, so an old link stops working at once.
"""

from __future__ import annotations

import asyncio
import json
import secrets
import ssl
import time
from dataclasses import dataclass
from pathlib import Path
from urllib.parse import quote, urlsplit, urlunsplit

import aiohttp
from aiohttp import web

COOKIE_NAME = "sst"
GATE_PARAM = "_ss"
OPEN_PATH = "/__ss/open"
DROP_REQUEST_HEADERS = {
    "host", "origin", "referer",
    "x-forwarded-for", "x-forwarded-host", "x-forwarded-proto", "x-forwarded-port",
    "forwarded", "via", "upgrade", "connection", "keep-alive", "proxy-connection",
}
DROP_RESPONSE_HEADERS = {"content-encoding", "content-length", "transfer-encoding", "connection", "keep-alive",
                         "x-frame-options", "content-security-policy", "content-security-policy-report-only"}
HOP_BY_HOP = {"upgrade", "connection", "keep-alive", "transfer-encoding", "te"}


@dataclass(frozen=True)
class SitePreviewSettings:
    host: str = "127.0.0.1"
    port: int = 4318
    public_origin: str = ""
    secure_cookies: bool = False
    frame_ancestors: tuple[str, ...] = ()

    def origin(self) -> str:
        if self.public_origin:
            return self.public_origin.rstrip("/")
        return f"http://{self.host}:{self.port}"


def token_matches(candidate: str, active: str) -> bool:
    if not candidate or not active:
        return False
    return secrets.compare_digest(candidate.encode(), active.encode())


def parse_target(value: str) -> tuple[str, str, int]:
    """Return ``(scheme, host, port)`` for a target such as ``https://127.0.0.1:7667``."""
    text = value.strip()
    scheme = "http"
    lowered = text.lower()
    for candidate in ("https://", "http://"):
        if lowered.startswith(candidate):
            scheme = candidate[:-3]
            text = text[len(candidate):]
            break
    host, _, port = text.rstrip("/").rpartition(":")
    if not host or not port.isdigit():
        raise ValueError("target must be host:port")
    number = int(port)
    if not 1 <= number <= 65535:
        raise ValueError("port out of range")
    return scheme, host.strip("[]"), number


class SitePreviewServer:
    """One active target, one token, one origin."""

    def __init__(self, settings: SitePreviewSettings, state_path: Path,
                 *, session: aiohttp.ClientSession | None = None) -> None:
        self.settings = settings
        self.state_path = state_path
        self._session = session
        self._runner: web.AppRunner | None = None
        self._port: int = settings.port
        self._insecure_ssl: ssl.SSLContext | None = None
        self._target: str = ""
        self._token: str = ""
        self._key: str = ""
        self._opened_at: float = 0.0

    @property
    def target(self) -> str:
        return self._target

    def origin(self) -> str:
        if self.settings.public_origin:
            return self.settings.public_origin.rstrip("/")
        return f"http://{self.settings.host}:{self._port}"

    @property
    def port(self) -> int:
        return self._port

    def url(self) -> str:
        return f"{self.origin()}/?t={self._token}" if self._token else ""

    def _save(self) -> None:
        self.state_path.parent.mkdir(parents=True, exist_ok=True)
        payload = {
            "target": self._target,
            "token": self._token,
            "openedAt": self._opened_at,
            "key": self._key,
            "port": self._port,
            "origin": self.origin(),
        }
        temporary = self.state_path.with_suffix(".tmp")
        temporary.write_text(json.dumps(payload), encoding="utf-8")
        temporary.chmod(0o600)
        temporary.replace(self.state_path)

    def _load(self) -> None:
        try:
            payload = json.loads(self.state_path.read_text(encoding="utf-8"))
        except (OSError, ValueError):
            return
        target, token = payload.get("target"), payload.get("token")
        if isinstance(target, str) and isinstance(token, str) and target and token:
            try:
                parse_target(target)
            except ValueError:
                return
            self._target, self._token = target, token
            self._opened_at = float(payload.get("openedAt") or 0.0)
            key = payload.get("key")
            if isinstance(key, str) and key:
                self._key = key

    def open(self, target: str) -> str:
        parse_target(target)
        if not self._key:
            self._key = secrets.token_urlsafe(24)
        self._target = target
        self._token = secrets.token_urlsafe(32)
        self._opened_at = time.time()
        self._save()
        return self.url()

    def close(self) -> None:
        self._target = ""
        self._token = ""
        self._opened_at = 0.0
        self._save()

    def authorized(self, request: web.Request) -> bool:
        token = self._token
        candidate = request.query.get(GATE_PARAM, "") or request.cookies.get(COOKIE_NAME, "")
        return bool(token) and bool(candidate) and secrets.compare_digest(candidate, token)

    async def start(self) -> None:
        if self._session is None:
            self._session = aiohttp.ClientSession(cookie_jar=aiohttp.CookieJar(unsafe=True))
        self._load()
        app = web.Application()
        app.router.add_route("*", "/{tail:.*}", self._handle)
        self._runner = web.AppRunner(app, access_log=None)
        await self._runner.setup()
        site = web.TCPSite(self._runner, self.settings.host, self.settings.port)
        await site.start()
        addresses = self._runner.addresses
        if addresses:
            self._port = int(addresses[0][1])

    async def stop(self) -> None:
        if self._runner is not None:
            await self._runner.cleanup()
            self._runner = None
        if self._session is not None:
            await self._session.close()
            self._session = None

    def _cookie_header(self) -> str:
        parts = [f"{COOKIE_NAME}={self._token}", "Path=/", "HttpOnly", "SameSite=Lax"]
        if self.settings.secure_cookies:
            parts.append("Secure")
        return "; ".join(parts)

    async def _handle_open(self, request: web.Request) -> web.StreamResponse:
        """Open a target for a caller on this machine, so a bare loopback link works."""
        if request.method != "POST":
            return web.Response(status=405, text="method not allowed")
        if not self._key or not token_matches(request.headers.get("X-SS-Key", ""), self._key):
            return web.Response(status=403, text="forbidden")
        try:
            payload = await request.json()
        except ValueError:
            return web.Response(status=400, text="invalid json")
        target = payload.get("target") if isinstance(payload, dict) else None
        if not isinstance(target, str) or not target.strip():
            return web.Response(status=400, text="target required")
        requested = target.strip()
        try:
            wanted = parse_target(requested)
        except ValueError as exc:
            return web.Response(status=400, text=str(exc))
        current = parse_target(self._target) if self._target else None
        if self._token and current == wanted:
            return web.json_response({"url": self.url(), "target": self._target, "reused": True})
        try:
            url = self.open(requested)
        except ValueError as exc:
            return web.Response(status=400, text=str(exc))
        return web.json_response({"url": url, "target": self._target})

    def _redirect_without(self, request: web.Request, param: str) -> web.Response:
        remaining = [(key, value) for key, value in request.query.items() if key != param]
        query = "&".join(f"{key}={quote(value)}" for key, value in remaining)
        location = f"{request.path}?{query}" if query else request.path
        response = web.Response(status=302, headers={"Location": location or "/"})
        response.headers.add("Set-Cookie", self._cookie_header())
        return response

    async def _handle(self, request: web.Request) -> web.StreamResponse:
        if request.path == OPEN_PATH:
            return await self._handle_open(request)
        issue_cookie = False
        gate = request.query.get(GATE_PARAM, "")
        if gate:
            if not token_matches(gate, self._token):
                return web.Response(status=403, text="forbidden")
            issue_cookie = True
        else:
            legacy = request.query.get("t", "")
            if legacy and token_matches(legacy, self._token):
                issue_cookie = True
        if issue_cookie:
            # Serve this request instead of redirecting: a webview that drops
            # cookies on a 3xx answer would land on a bare path and be refused.
            return await self._dispatch(request, issue_cookie=True)
        return await self._dispatch(request)

    async def _dispatch(self, request: web.Request, *, issue_cookie: bool = False) -> web.StreamResponse:
        if not issue_cookie and not self.authorized(request):
            return web.Response(status=403, text="forbidden")
        if not self._target:
            return web.Response(status=503, text="no site")
        if request.headers.get("Upgrade", "").lower() == "websocket":
            return await self._proxy_websocket(request)
        return await self._proxy_http(request, issue_cookie=issue_cookie)

    def _upstream_url(self, request: web.Request) -> str:
        scheme, host, port = parse_target(self._target)
        query = request.query_string
        path = request.path
        return f"{scheme}://{host}:{port}{path}" + (f"?{query}" if query else "")

    def _ssl_context(self) -> ssl.SSLContext | None:
        # Any hop may turn out to be TLS: a plain-http target often redirects to
        # its own https port, and loopback certificates are self-signed.
        if self._insecure_ssl is None:
            context = ssl.create_default_context()
            context.check_hostname = False
            context.verify_mode = ssl.CERT_NONE
            self._insecure_ssl = context
        return self._insecure_ssl

    def _request_headers(self, request: web.Request) -> dict[str, str]:
        headers = {name: value for name, value in request.headers.items()
                   if name.lower() not in DROP_REQUEST_HEADERS}
        headers["Host"] = self._target_host_port()
        site_cookies = self._site_cookies(request)
        if site_cookies:
            headers["Cookie"] = site_cookies
        return headers

    def _site_cookies(self, request: web.Request) -> str:
        """Forward the target's own cookies, never our gate cookie."""
        pairs: list[str] = []
        for chunk in request.headers.getall("Cookie", []):
            for part in chunk.split(";"):
                name = part.split("=", 1)[0].strip().lower()
                if name and name != COOKIE_NAME:
                    pairs.append(part.strip())
        return "; ".join(pairs)

    def _target_host_port(self) -> str:
        _scheme, host, port = parse_target(self._target)
        return f"{host}:{port}"

    async def _proxy_http(self, request: web.Request, *, issue_cookie: bool = False) -> web.StreamResponse:
        assert self._session is not None
        headers = self._request_headers(request)
        body = await request.read() if request.can_read_body else None
        try:
            upstream = await self._session.request(
                request.method, self._upstream_url(request), headers=headers, data=body,
                allow_redirects=True, timeout=aiohttp.ClientTimeout(total=120),
                ssl=self._ssl_context(),
            )
        except (OSError, aiohttp.ClientError, asyncio.TimeoutError):
            return web.Response(status=502, text="target unavailable")
        async with upstream:
            response = web.StreamResponse(status=upstream.status)
            for name, value in upstream.headers.items():
                if name.lower() in DROP_RESPONSE_HEADERS:
                    continue
                response.headers.add(name, self._rewrite_location_header(name, value))
            cookie = upstream.headers.getall("Set-Cookie", [])
            if cookie:
                del response.headers["Set-Cookie"]
                for item in cookie:
                    rewritten = self._rewrite_set_cookie(item)
                    if rewritten:
                        response.headers.add("Set-Cookie", rewritten)
            if issue_cookie:
                response.headers.add("Set-Cookie", self._cookie_header())
            if self.settings.frame_ancestors:
                response.headers["Content-Security-Policy"] = (
                    "frame-ancestors " + " ".join(self.settings.frame_ancestors)
                )
            await response.prepare(request)
            async for chunk in upstream.content.iter_chunked(65536):
                await response.write(chunk)
            await response.write_eof()
            return response

    def _rewrite_location_header(self, name: str, value: str) -> str:
        lowered = name.lower()
        if lowered == "location":
            return self._local_path(value)
        if lowered == "refresh" and "url=" in value.lower():
            head, _, url = value.partition("url=")
            return f"{head}url={self._local_path(url.strip())}"
        return value

    def _local_path(self, value: str) -> str:
        """Keep an absolute redirect to the target itself on our own origin."""
        parsed = urlsplit(value)
        if parsed.scheme not in {"http", "https"} or not parsed.netloc:
            return value
        _scheme, host, port = parse_target(self._target)
        if parsed.netloc not in {f"{host}:{port}", host}:
            return value
        query = f"?{parsed.query}" if parsed.query else ""
        return f"{parsed.path or '/'}{query}"

    @staticmethod
    def _rewrite_set_cookie(value: str) -> str:
        name = value.split("=", 1)[0].strip().lower()
        if name == COOKIE_NAME:
            return ""
        parts = [part.strip() for part in value.split(";")]
        kept = [part for part in parts if not part.lower().startswith("domain=")]
        return "; ".join(kept)

    async def _proxy_websocket(self, request: web.Request) -> web.StreamResponse:
        assert self._session is not None
        scheme, host, port = parse_target(self._target)
        client = web.WebSocketResponse()
        await client.prepare(request)
        try:
            upstream = await self._session.ws_connect(
                f"{scheme}://{host}:{port}{request.path_qs}",
                headers={"Host": f"{host}:{port}"},
                ssl=self._ssl_context(),
                timeout=aiohttp.ClientWSTimeout(ws_close=30.0),
            )
        except (OSError, aiohttp.ClientError, asyncio.TimeoutError):
            await client.close()
            return client

        async def pump_to_upstream() -> None:
            async for message in client:
                if message.type == web.WSMsgType.TEXT:
                    await upstream.send_str(message.data)
                elif message.type == web.WSMsgType.BINARY:
                    await upstream.send_bytes(message.data)
                elif message.type in {web.WSMsgType.CLOSE, web.WSMsgType.ERROR}:
                    break

        async def pump_to_client() -> None:
            async for message in upstream:
                if message.type == aiohttp.WSMsgType.TEXT:
                    await client.send_str(message.data)
                elif message.type == aiohttp.WSMsgType.BINARY:
                    await client.send_bytes(message.data)
                elif message.type in {aiohttp.WSMsgType.CLOSE, aiohttp.WSMsgType.ERROR}:
                    break

        await asyncio.gather(pump_to_upstream(), pump_to_client(), return_exceptions=True)
        await upstream.close()
        await client.close()
        return client
