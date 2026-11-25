from __future__ import annotations

import asyncio
import importlib.util
from pathlib import Path

import pytest

MODULE_PATH = Path(__file__).resolve().parents[2] / "scripts" / "sitesplice.py"
spec = importlib.util.spec_from_file_location("sitesplice", MODULE_PATH)
assert spec and spec.loader
sitesplice = importlib.util.module_from_spec(spec)
spec.loader.exec_module(sitesplice)


@pytest.fixture(autouse=True)
def state(tmp_path, monkeypatch):
    monkeypatch.setenv("SITESPLICE_DIR", str(tmp_path))
    return tmp_path


def test_parse_target_accepts_host_and_port():
    assert sitesplice.parse_target("127.0.0.1:4317") == "127.0.0.1:4317"
    assert sitesplice.parse_target("localhost:8080") == "localhost:8080"
    assert sitesplice.parse_target(" [::1]:5678 ") == "[::1]:5678"


@pytest.mark.parametrize("value", ["", "localhost", "localhost:0", "localhost:70000",
                                   "host:abc", "a:b:1", "127.0.0.1:19100", "127.0.0.1:19199",
                                   "0.0.0.0:80"])
def test_parse_target_rejects(value):
    with pytest.raises(ValueError):
        sitesplice.parse_target(value)


def test_state_round_trip_and_clear(state):
    assert sitesplice.read_state() is None
    created = sitesplice.write_state("127.0.0.1:4317", "token-1")
    assert sitesplice.read_state() == ("127.0.0.1:4317", "token-1", created)
    assert (state / "proxied-host.txt").stat().st_mode & 0o777 == 0o600
    sitesplice.clear_state()
    assert sitesplice.read_state() is None


def test_state_ignores_corrupt_registry(state):
    (state / "proxied-host.txt").write_text("garbage", encoding="utf-8")
    assert sitesplice.read_state() is None


def test_rewrite_request_head_points_host_at_target():
    head = (b"GET /m/1?t=x HTTP/1.1\r\nHost: s.d.agent.wwire.su\r\n"
            b"Origin: https://d.agent.wwire.su\r\nReferer: https://d.agent.wwire.su/\r\n"
            b"X-SS-Key: secret\r\nX-Forwarded-For: 1.2.3.4\r\n"
            b"Cookie: sst=abc\r\n\r\n")
    out = sitesplice.rewrite_request_head(head, "127.0.0.1:4317").decode()
    assert "Host: 127.0.0.1:4317" in out
    assert "Origin" not in out and "Referer" not in out
    assert "X-SS-Key" not in out and "X-Forwarded-For" not in out
    assert "Cookie: sst=abc" in out
    assert out.endswith("Connection: close\r\n\r\n")


def test_rewrite_request_head_keeps_websocket_upgrade():
    head = (b"GET /ws HTTP/1.1\r\nHost: s.d.agent.wwire.su\r\nConnection: Upgrade\r\n"
            b"Upgrade: websocket\r\n\r\n")
    out = sitesplice.rewrite_request_head(head, "127.0.0.1:4317").decode()
    assert "Connection: Upgrade" in out
    assert "Upgrade: websocket" in out


def test_rewrite_response_head_strips_cookie_domain_and_our_cookie():
    head = (b"HTTP/1.1 200 OK\r\nSet-Cookie: sid=1; Domain=127.0.0.1; Path=/\r\n"
            b"Set-Cookie: sst=attacker; Path=/\r\nContent-Type: text/html\r\n\r\n")
    out = sitesplice.rewrite_response_head(head).decode()
    assert "Domain=127.0.0.1" not in out
    assert "sid=1" in out
    assert "sst=attacker" not in out


def test_auth_grants_cookie_for_url_token_and_for_cookie_token():
    sitesplice.write_state("127.0.0.1:4317", "good")
    code, body = sitesplice.auth_decision(b"GET /auth HTTP/1.1\r\nX-SS-Arg: good\r\n\r\n")
    assert code == 200
    assert b"X-SS-Cookie: sst=good; Path=/; Secure; HttpOnly; SameSite=Lax" in body
    code, body = sitesplice.auth_decision(b"GET /auth HTTP/1.1\r\nX-SS-Token: good\r\n\r\n")
    assert code == 200 and b"X-SS-Cookie" not in body
    assert sitesplice.auth_decision(b"GET /auth HTTP/1.1\r\nX-SS-Token: bad\r\n\r\n")[0] == 403
    assert sitesplice.auth_decision(b"GET /auth HTTP/1.1\r\n\r\n")[0] == 403


def test_auth_refuses_everything_without_an_active_site():
    assert sitesplice.auth_decision(b"GET /auth HTTP/1.1\r\nX-SS-Arg: x\r\n\r\n")[0] == 403


async def test_relay_forwards_to_target_with_rewritten_host():
    received: dict[str, str] = {}

    async def target(reader: asyncio.StreamReader, writer: asyncio.StreamWriter) -> None:
        head = await reader.readuntil(b"\r\n\r\n")
        received["head"] = head.decode("latin-1")
        writer.write(b"HTTP/1.1 200 OK\r\nSet-Cookie: sid=1; Domain=127.0.0.1\r\n"
                     b"Content-Length: 2\r\n\r\nok")
        await writer.drain()
        writer.close()

    upstream = await asyncio.start_server(target, "127.0.0.1", 0)
    port = upstream.sockets[0].getsockname()[1]
    sitesplice.write_state(f"127.0.0.1:{port}", "good")
    key = sitesplice.ensure_key()

    relay = await asyncio.start_server(sitesplice.handle_site, "127.0.0.1", 0)
    relay_port = relay.sockets[0].getsockname()[1]
    reader, writer = await asyncio.open_connection("127.0.0.1", relay_port)
    writer.write(f"GET / HTTP/1.1\r\nHost: s.d.agent.wwire.su\r\nX-SS-Key: {key}\r\n\r\n".encode())
    await writer.drain()
    response = await reader.read()
    writer.close()
    relay.close()
    upstream.close()

    assert b"200 OK" in response and b"ok" in response
    assert b"Domain=127.0.0.1" not in response
    assert f"Host: 127.0.0.1:{port}" in received["head"]


async def test_relay_rejects_connection_without_the_key():
    sitesplice.write_state("127.0.0.1:1", "good")
    relay = await asyncio.start_server(sitesplice.handle_site, "127.0.0.1", 0)
    relay_port = relay.sockets[0].getsockname()[1]
    reader, writer = await asyncio.open_connection("127.0.0.1", relay_port)
    writer.write(b"GET / HTTP/1.1\r\nHost: s.d.agent.wwire.su\r\n\r\n")
    await writer.drain()
    response = await reader.read()
    writer.close()
    relay.close()
    assert response.startswith(b"HTTP/1.1 403")
