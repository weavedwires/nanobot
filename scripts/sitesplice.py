#!/usr/bin/env python3
"""Single-host relay that exposes one local service through nginx.

nginx terminates TLS for the public host and proxies everything here. This
process keeps no queue of slots: exactly one target is active at a time, named
in ``proxied-host.txt``. Every connection must carry the relay key that nginx
adds, every request must pass the token gate that the second listener answers,
and only then is a byte allowed to reach the target.

State lives in ``$SITESPLICE_DIR`` (default ``~/.nanobot/sitesplice``):

    proxied-host.txt   active target, token, creation stamp (mode 600)
    relay.key          shared key between nginx and this process (mode 600)
    serve.log          stdout/stderr of the background listener
"""

from __future__ import annotations

import argparse
import asyncio
import hmac
import os
import re
import secrets
import socket
import subprocess
import sys
import time
from datetime import datetime, timezone
from pathlib import Path
from urllib.parse import urlsplit

SITE_PORT = 19100
AUTH_PORT = 19199
PUBLIC_HOST = os.environ.get("SITESPLICE_PUBLIC_HOST", "s.d.agent.wwire.su")
COOKIE_NAME = "sst"
HEAD_LIMIT = 64 * 1024
CONNECT_TIMEOUT = 5.0
FORWARDED_DROP = {
    "origin", "referer", "x-ss-key", "forwarded", "via",
    "x-forwarded-for", "x-forwarded-host", "x-forwarded-proto", "x-forwarded-port",
}
_TARGET_RE = re.compile(r"^(?P<host>\[[0-9a-fA-F:]+\]|[A-Za-z0-9._-]{1,253}):(?P<port>\d{1,5})$")


def state_dir() -> Path:
    return Path(os.environ.get("SITESPLICE_DIR") or Path.home() / ".nanobot" / "sitesplice")


def registry_path() -> Path:
    return state_dir() / "proxied-host.txt"


def key_path() -> Path:
    return state_dir() / "relay.key"


def log_path() -> Path:
    return state_dir() / "serve.log"


def parse_target(text: str) -> str:
    """Return a normalised ``host:port`` or raise ValueError."""
    match = _TARGET_RE.match(text.strip())
    if match is None:
        raise ValueError("target must be host:port")
    port = int(match.group("port"))
    if not 1 <= port <= 65535:
        raise ValueError("port out of range")
    if port in {SITE_PORT, AUTH_PORT}:
        raise ValueError("refusing to relay to the relay itself")
    host = match.group("host")
    if host == "0.0.0.0":
        raise ValueError("0.0.0.0 is not a target")
    return f"{host}:{port}"


def read_state() -> tuple[str, str, str] | None:
    """Return ``(target, token, created)`` for the active site, if any."""
    try:
        raw = registry_path().read_text(encoding="utf-8").strip()
    except OSError:
        return None
    if not raw:
        return None
    fields = raw.split("\t")
    if len(fields) != 3:
        return None
    created, target, token = fields
    try:
        target = parse_target(target)
    except ValueError:
        return None
    if not token:
        return None
    return target, token, created


def write_state(target: str, token: str) -> str:
    directory = state_dir()
    directory.mkdir(parents=True, exist_ok=True)
    created = datetime.now(timezone.utc).replace(microsecond=0).isoformat()
    path = registry_path()
    temporary = path.with_suffix(".tmp")
    temporary.write_text(f"{created}\t{target}\t{token}", encoding="utf-8")
    temporary.chmod(0o600)
    temporary.replace(path)
    return created


def clear_state() -> None:
    registry_path().unlink(missing_ok=True)


def relay_key() -> str:
    path = key_path()
    try:
        return path.read_text(encoding="utf-8").strip()
    except OSError:
        return ""


def ensure_key() -> str:
    key = relay_key()
    if key:
        return key
    state_dir().mkdir(parents=True, exist_ok=True)
    key = secrets.token_urlsafe(32)
    path = key_path()
    path.write_text(key, encoding="utf-8")
    path.chmod(0o600)
    return key


def site_url(token: str) -> str:
    return f"https://{PUBLIC_HOST}/?t={token}"


def rewrite_request_head(head: bytes, target: str) -> bytes:
    """Point the request at the target, dropping what must not travel with it."""
    text = head.decode("latin-1")
    lines = text.split("\r\n")
    if not lines or not lines[0]:
        raise ValueError("empty request head")
    kept: list[str] = [lines[0]]
    upgrade = False
    for line in lines[1:]:
        if not line:
            continue
        name, _, value = line.partition(":")
        lowered = name.strip().lower()
        if lowered in FORWARDED_DROP or lowered == "host" or lowered == "connection":
            upgrade = upgrade or (lowered == "connection" and "upgrade" in value.lower())
            continue
        kept.append(f"{name}:{value}")
    kept.append(f"Host: {target}")
    kept.append("Connection: Upgrade" if upgrade else "Connection: close")
    return ("\r\n".join(kept) + "\r\n\r\n").encode("latin-1")


def rewrite_response_head(head: bytes) -> bytes:
    """Keep the target's cookies but never let it set our gate or leak a domain."""
    text = head.decode("latin-1")
    lines = text.split("\r\n")
    kept: list[str] = [lines[0]] if lines else [""]
    for line in lines[1:]:
        if not line:
            continue
        name, _, value = line.partition(":")
        if name.strip().lower() == "set-cookie":
            if value.strip().split("=", 1)[0].strip().lower() == COOKIE_NAME:
                continue
            value = re.sub(r";\s*domain=[^;]*", "", value, flags=re.IGNORECASE)
        kept.append(f"{name}:{value}")
    return ("\r\n".join(kept) + "\r\n\r\n").encode("latin-1")


def header_value(head: bytes, name: str) -> str:
    wanted = name.lower().encode("latin-1")
    for line in head.split(b"\r\n")[1:]:
        if not line:
            break
        key, _, value = line.partition(b":")
        if key.strip().lower() == wanted:
            return value.strip().decode("latin-1")
    return ""


def status_line(code: int, reason: str) -> bytes:
    return f"HTTP/1.1 {code} {reason}\r\nContent-Length: 0\r\nConnection: close\r\n\r\n".encode("latin-1")


def token_matches(candidate: str, active: str) -> bool:
    if not candidate or not active:
        return False
    return hmac.compare_digest(candidate.encode(), active.encode())


def auth_decision(head: bytes) -> tuple[int, bytes]:
    """Answer nginx ``auth_request``: 200 with a cookie, or a refusal."""
    state = read_state()
    if state is None:
        return 403, status_line(403, "Forbidden")
    _target, token, _created = state
    from_query = header_value(head, "x-ss-arg")
    from_cookie = header_value(head, "x-ss-token")
    if token_matches(from_query, token):
        cookie = f"{COOKIE_NAME}={token}; Path=/; Secure; HttpOnly; SameSite=Lax"
        body = (
            "HTTP/1.1 200 OK\r\nContent-Length: 0\r\n"
            f"X-SS-Cookie: {cookie}\r\nConnection: close\r\n\r\n"
        ).encode("latin-1")
        return 200, body
    if token_matches(from_cookie, token):
        return 200, status_line(200, "OK")
    return 403, status_line(403, "Forbidden")


async def read_head(reader: asyncio.StreamReader) -> bytes:
    head = await asyncio.wait_for(reader.readuntil(b"\r\n\r\n"), timeout=CONNECT_TIMEOUT)
    if len(head) > HEAD_LIMIT:
        raise ValueError("request head too large")
    return head


async def pump(source: asyncio.StreamReader, sink: asyncio.StreamWriter) -> None:
    try:
        while chunk := await source.read(65536):
            sink.write(chunk)
            await sink.drain()
    except (ConnectionError, asyncio.IncompleteReadError):
        pass
    finally:
        try:
            sink.close()
        except ConnectionError:
            pass


def note(message: str) -> None:
    stamp = datetime.now().strftime("%Y-%m-%d %H:%M:%S")
    print(f"{stamp} {message}", flush=True)


async def handle_site(reader: asyncio.StreamReader, writer: asyncio.StreamWriter) -> None:
    peer = writer.get_extra_info("peername")
    try:
        head = await read_head(reader)
    except (asyncio.TimeoutError, asyncio.LimitOverrunError, ConnectionError, ValueError,
            asyncio.IncompleteReadError):
        writer.close()
        return
    expected = relay_key()
    if not expected or not token_matches(header_value(head, "x-ss-key"), expected):
        note(f"deny relay-key peer={peer}")
        writer.write(status_line(403, "Forbidden"))
        await writer.drain()
        writer.close()
        return
    state = read_state()
    if state is None:
        writer.write(status_line(503, "Service Unavailable"))
        await writer.drain()
        writer.close()
        return
    target, _token, _created = state
    host, _, port = target.rpartition(":")
    try:
        upstream_reader, upstream_writer = await asyncio.wait_for(
            asyncio.open_connection(host.strip("[]"), int(port)), timeout=CONNECT_TIMEOUT,
        )
    except (OSError, asyncio.TimeoutError) as exc:
        note(f"target-down target={target} error={exc}")
        writer.write(status_line(502, "Bad Gateway"))
        await writer.drain()
        writer.close()
        return
    try:
        upstream_writer.write(rewrite_request_head(head, target))
    except ValueError:
        upstream_writer.close()
        writer.close()
        return
    response_pending = True

    async def client_to_target() -> None:
        await pump(reader, upstream_writer)

    async def target_to_client() -> None:
        nonlocal response_pending
        try:
            while True:
                if response_pending:
                    try:
                        head_bytes = await upstream_reader.readuntil(b"\r\n\r\n")
                    except (asyncio.IncompleteReadError, asyncio.LimitOverrunError):
                        break
                    writer.write(rewrite_response_head(head_bytes))
                    await writer.drain()
                    response_pending = False
                    continue
                chunk = await upstream_reader.read(65536)
                if not chunk:
                    break
                writer.write(chunk)
                await writer.drain()
        except ConnectionError:
            pass
        finally:
            response_pending = False
            writer.close()

    await asyncio.gather(
        asyncio.create_task(client_to_target()),
        asyncio.create_task(target_to_client()),
        return_exceptions=True,
    )


async def handle_auth(reader: asyncio.StreamReader, writer: asyncio.StreamWriter) -> None:
    try:
        head = await read_head(reader)
    except (asyncio.TimeoutError, asyncio.LimitOverrunError, ConnectionError, ValueError,
            asyncio.IncompleteReadError):
        writer.close()
        return
    request_line = head.split(b"\r\n", 1)[0].decode("latin-1")
    parts = request_line.split(" ")
    path = urlsplit(parts[1]).path if len(parts) > 1 else ""
    if path != "/auth":
        writer.write(status_line(404, "Not Found"))
    else:
        code, body = auth_decision(head)
        if code == 403:
            note(f"deny token peer={writer.get_extra_info('peername')} "
                 f"ua={header_value(head, 'user-agent')[:40]!r}")
        writer.write(body)
    await writer.drain()
    writer.close()


async def serve() -> None:
    ensure_key()
    await asyncio.start_server(handle_site, "127.0.0.1", SITE_PORT, reuse_address=True)
    await asyncio.start_server(handle_auth, "127.0.0.1", AUTH_PORT, reuse_address=True)
    state = read_state()
    note(f"serving site={SITE_PORT} auth={AUTH_PORT} target={state[0] if state else '-'}")
    await asyncio.Event().wait()


def listening(port: int) -> bool:
    with socket.socket() as probe:
        probe.settimeout(0.3)
        return probe.connect_ex(("127.0.0.1", port)) == 0


def ensure_server() -> None:
    if listening(SITE_PORT) and listening(AUTH_PORT):
        return
    state_dir().mkdir(parents=True, exist_ok=True)
    with log_path().open("ab") as log:
        subprocess.Popen(
            [sys.executable, str(Path(__file__).resolve()), "serve"],
            stdout=log, stderr=log, stdin=subprocess.DEVNULL,
            start_new_session=True, close_fds=True,
        )
    for _ in range(40):
        if listening(SITE_PORT) and listening(AUTH_PORT):
            return
        time.sleep(0.05)


def cmd_up(args: argparse.Namespace) -> int:
    target = parse_target(args.target)
    token = secrets.token_urlsafe(32)
    write_state(target, token)
    ensure_key()
    ensure_server()
    print(f"target\t{target}")
    print(f"url\t{site_url(token)}")
    return 0


def cmd_off(_args: argparse.Namespace) -> int:
    clear_state()
    print("off")
    return 0


def cmd_show(_args: argparse.Namespace) -> int:
    state = read_state()
    if state is None:
        print("no active site")
        return 0
    target, token, created = state
    print(f"target\t{target}")
    print(f"created\t{created}")
    print(f"url\t{site_url(token)}")
    print(f"serving\t{str(listening(SITE_PORT) and listening(AUTH_PORT)).lower()}")
    return 0


def cmd_resume(_args: argparse.Namespace) -> int:
    if read_state() is None:
        print("nothing to resume")
        return 0
    ensure_key()
    ensure_server()
    print("resumed")
    return 0


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(prog="sitesplice", description=__doc__)
    sub = parser.add_subparsers(dest="command", required=True)
    up = sub.add_parser("up", help="point the public host at host:port")
    up.add_argument("target")
    up.set_defaults(func=cmd_up)
    off = sub.add_parser("off", help="close the public host")
    off.set_defaults(func=cmd_off)
    show = sub.add_parser("show", help="print the active target")
    show.set_defaults(func=cmd_show)
    serve_cmd = sub.add_parser("serve", help="run the listeners in the foreground")
    serve_cmd.set_defaults(func=lambda _args: asyncio.run(serve()) or 0)
    resume = sub.add_parser("resume", help="start the listeners if a site is active")
    resume.set_defaults(func=cmd_resume)
    args = parser.parse_args(argv)
    return int(args.func(args) or 0)


if __name__ == "__main__":
    raise SystemExit(main())
