"""Serve one local service to the WebUI on its own origin.

The chat shows an embedded site as an iframe, and an iframe needs an origin of
its own: put the service on the WebUI origin and its JavaScript would reach the
WebUI's own API and storage. This server therefore listens on a separate port
(configurable, next to the WebUI port) and proxies to exactly one local target
at a time.

It needs no reverse proxy and no external daemon: on a workstation the bot
serves it on ``127.0.0.1:<port>`` and the link is ``http://127.0.0.1:<port>``;
behind nginx the public origin is configured instead and nginx only forwards.

Every request is gated on a token: the first hit carries ``nanobot_token``, as a
parameter or a ``Nanobot-Token`` header, and this server trades it for an
HttpOnly cookie, so later requests, subresources and the WebSocket handshake
carry the cookie instead of the URL. Closing the site drops the token, so an old
link stops working at once.

Apart from that gate the proxy stays out of the way: the path and the query the
link names are opened as given (a viewer's own ``t`` included), the
``nanobot_token`` parameter is removed before the target sees it, ``Origin`` and
``Referer`` are rewritten to the target's own origin, and the body travels byte for byte with
its ``Content-Encoding``, so the target's own rules about itself still hold. The
only headers the relay decides for itself are the three that would keep the page
out of a frame: ``X-Frame-Options`` is dropped and ``frame-ancestors`` is
replaced, leaving the rest of the target's policy in place.
"""

from __future__ import annotations

import asyncio
import json
import secrets
import ssl
import time
from dataclasses import dataclass
from pathlib import Path
from urllib.parse import parse_qsl, urlencode, urlsplit, urlunsplit

import aiohttp
from aiohttp import web

TOKEN_COOKIE = "nanobot_token"
TOKEN_PARAM = "nanobot_token"
TOKEN_HEADER = "Nanobot-Token"
DROP_REQUEST_HEADERS = {
    "host",
    "x-forwarded-for", "x-forwarded-host", "x-forwarded-proto", "x-forwarded-port",
    "forwarded", "via", "upgrade", "connection", "keep-alive", "proxy-connection",
    TOKEN_HEADER.lower(),
}
DROP_RESPONSE_HEADERS = {"transfer-encoding", "connection", "keep-alive",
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


def split_target(value: str) -> tuple[str, str, int, str, str]:
    """Split a target into ``(scheme, host, port, path, query)``.

    A target may name a page of the service, not only its address:
    ``https://127.0.0.1:7667/m/x?t=abc``. The path and the query belong to the
    service and travel with the link, so a viewer that keeps its own token in
    the URL arrives where it points.
    """
    text = value.strip().split("#", 1)[0]
    scheme = "http"
    lowered = text.lower()
    for candidate in ("https://", "http://"):
        if lowered.startswith(candidate):
            scheme = candidate[:-3]
            text = text[len(candidate):]
            break
    address, _, remainder = text.partition("/")
    path, _, query = remainder.partition("?")
    host, _, port = address.rpartition(":")
    if not host or not port.isdigit():
        raise ValueError("target must be host:port")
    number = int(port)
    if not 1 <= number <= 65535:
        raise ValueError("port out of range")
    return scheme, host.strip("[]"), number, f"/{path}" if path else "", query


def parse_target(value: str) -> tuple[str, str, int]:
    """Return ``(scheme, host, port)`` for a target such as ``https://127.0.0.1:7667``."""
    scheme, host, port, _path, _query = split_target(value)
    return scheme, host, port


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
        self._entry_path: str = ""
        self._entry_query: str = ""
        self._nanobot_token: str = ""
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
        if not self._nanobot_token:
            return ""
        query = [(TOKEN_PARAM, self._nanobot_token)]
        query += [
            (key, value)
            for key, value in parse_qsl(self._entry_query, keep_blank_values=True)
            if key != TOKEN_PARAM
        ]
        return f"{self.origin()}{self._entry_path}?{urlencode(query)}"

    def _save(self) -> None:
        self.state_path.parent.mkdir(parents=True, exist_ok=True)
        payload = {
            "target": self._target,
            "entryPath": self._entry_path,
            "entryQuery": self._entry_query,
            "token": self._nanobot_token,
            "openedAt": self._opened_at,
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
            self._target, self._nanobot_token = target, token
            path = payload.get("entryPath")
            query = payload.get("entryQuery")
            self._entry_path = path if isinstance(path, str) and path.startswith("/") else ""
            self._entry_query = query if isinstance(query, str) else ""
            self._opened_at = float(payload.get("openedAt") or 0.0)

    def open(self, target: str) -> str:
        scheme, host, port, path, query = split_target(target)
        self._target = f"{scheme}://{host}:{port}"
        self._entry_path = path
        self._entry_query = query
        self._nanobot_token = secrets.token_urlsafe(32)
        self._opened_at = time.time()
        self._save()
        return self.url()

    def close(self) -> None:
        self._target = ""
        self._entry_path = ""
        self._entry_query = ""
        self._nanobot_token = ""
        self._opened_at = 0.0
        self._save()

    def authorized(self, request: web.Request) -> bool:
        return token_matches(self._presented_token(request), self._nanobot_token)

    @staticmethod
    def _presented_token(request: web.Request) -> str:
        """Wherever the token arrives: the parameter, the cookie, the header."""
        return (
            request.query.get(TOKEN_PARAM, "")
            or request.cookies.get(TOKEN_COOKIE, "")
            or request.headers.get(TOKEN_HEADER, "")
        )

    async def start(self) -> None:
        if self._session is None:
            self._session = aiohttp.ClientSession(cookie_jar=aiohttp.CookieJar(unsafe=True), auto_decompress=False)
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
        parts = [f"{TOKEN_COOKIE}={self._nanobot_token}", "Path=/", "HttpOnly"]
        if self.settings.secure_cookies:
            parts.extend(("Secure", "SameSite=None"))
        else:
            parts.append("SameSite=Lax")
        return "; ".join(parts)

    async def _handle(self, request: web.Request) -> web.StreamResponse:
        gate = request.query.get(TOKEN_PARAM, "") or request.headers.get(TOKEN_HEADER, "")
        if gate and not token_matches(gate, self._nanobot_token):
            return web.Response(status=403, text="forbidden")
        # Serve the hit instead of redirecting: a webview that drops cookies on a
        # 3xx answer would land on a bare path and be refused.
        return await self._dispatch(request, issue_cookie=bool(request.query.get(TOKEN_PARAM)))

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
        query = self._upstream_query(request.query_string)
        path = request.path
        return f"{scheme}://{host}:{port}{path}" + (f"?{query}" if query else "")

    @staticmethod
    def _upstream_query(query_string: str) -> str:
        """Our gate token is ours alone: the target never sees it."""
        kept = [
            chunk
            for chunk in query_string.split("&")
            if chunk and chunk.split("=", 1)[0] != TOKEN_PARAM
        ]
        return "&".join(kept)

    def _target_origin(self) -> str:
        scheme, host, port = parse_target(self._target)
        return f"{scheme}://{host}:{port}"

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
        origin = self._target_origin()
        if request.headers.get("Origin"):
            headers["Origin"] = origin
        referer = request.headers.get("Referer")
        if referer:
            parsed = urlsplit(referer)
            if parsed.scheme in {"http", "https"} and parsed.netloc:
                rewritten = urlsplit(origin)
                headers["Referer"] = urlunsplit(
                    (rewritten.scheme, rewritten.netloc, parsed.path or "/", parsed.query, ""),
                )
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
                if name and name != TOKEN_COOKIE:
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
                if name.lower() == "content-length" and (
                    request.method == "HEAD" or upstream.status in {204, 304}
                ):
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
            policy = self._frame_ancestors_policy(
                upstream.headers.getall("Content-Security-Policy", []),
            )
            if policy:
                response.headers["Content-Security-Policy"] = policy
            await response.prepare(request)
            async for chunk in upstream.content.iter_chunked(65536):
                await response.write(chunk)
            await response.write_eof()
            return response

    def _frame_ancestors_policy(self, policies: list[str]) -> str:
        """Keep the target's own policy, replacing only what a frame decides.

        Everything the target asked for (scripts, connects, images) travels
        untouched; only ``frame-ancestors`` is ours, because who may frame the
        page is exactly what the relay exists to change.
        """
        directives: list[str] = []
        for policy in policies:
            for directive in policy.split(";"):
                text = directive.strip()
                if text and not text.lower().startswith("frame-ancestors"):
                    directives.append(text)
        if self.settings.frame_ancestors:
            directives.append("frame-ancestors " + " ".join(self.settings.frame_ancestors))
        return "; ".join(directives)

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
        if name == TOKEN_COOKIE:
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
            query = self._upstream_query(request.query_string)
            target = f"{scheme}://{host}:{port}{request.path}" + (f"?{query}" if query else "")
            upstream = await self._session.ws_connect(
                target,
                headers={"Host": f"{host}:{port}", "Origin": self._target_origin()},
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
