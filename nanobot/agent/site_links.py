"""Recognise a site handed over through the same media list as files.

An attachment entry may name a relayed site instead of a file. The spellings
people and models produce differ — quotes, backticks, a doubled scheme, a
trailing bracket — so the parser accepts all of them and refuses anything that
is not an http(s) URL.
"""

from __future__ import annotations

import re
from typing import Iterable
from urllib.parse import urlsplit, urlunsplit

SITE_PREFIXES = ("site://", "site:")
_TRIM = " \t\r\n\"'`«»“”„<>[](){}"
_TRAILING = ".,;:!?"


def _strip_wrapping(value: str) -> str:
    while True:
        trimmed = value.strip().strip(_TRIM).rstrip(_TRAILING)
        if trimmed == value:
            return trimmed
        value = trimmed


def _scheme_for(remainder: str) -> str:
    host = remainder.split("/", 1)[0]
    bare = host.rsplit(":", 1)[0] if host.count(":") == 1 else host
    return "http" if bare in {"127.0.0.1", "localhost", "[::1]", "::1"} else "https"


def parse_site_media(entry: object) -> str | None:
    """Return the http(s) URL an entry points at, or None when it is not a site."""
    if not isinstance(entry, str):
        return None
    raw = _strip_wrapping(entry)
    lowered = raw.lower()
    for prefix in SITE_PREFIXES:
        if lowered.startswith(prefix):
            raw = raw[len(prefix):]
            break
    else:
        return None
    raw = _strip_wrapping(raw)
    if not raw.lower().startswith(("http://", "https://")):
        if re.match(r"^[a-z][a-z0-9+.-]*://", raw, re.IGNORECASE):
            return None
        if raw.startswith("//"):
            raw = f"https:{raw}"
        else:
            candidate = raw.split("/", 1)[0].split("?", 1)[0]
            if "." not in candidate and ":" not in candidate:
                return None
            raw = f"{_scheme_for(raw)}://{raw}"
    parsed = urlsplit(raw)
    if parsed.scheme not in {"http", "https"} or not parsed.netloc:
        return None
    return raw


def split_site_media(media: Iterable[object]) -> tuple[list[str], list[object]]:
    """Separate site entries from file entries, keeping the files in order."""
    sites: list[str] = []
    files: list[object] = []
    for entry in media:
        url = parse_site_media(entry)
        if url is None:
            files.append(entry)
        else:
            sites.append(url)
    return sites, files


def site_markdown(urls: Iterable[str]) -> str:
    """Render sites the WebUI embeds, one link per line."""
    return "\n".join(f"[Сайт](site:{url})" for url in urls)


LOOPBACK_HOSTS = {"localhost", "127.0.0.1", "::1", "[::1]", "0.0.0.0"}


def loopback_target(url: str) -> str | None:
    """``http://127.0.0.1:7667/m/x?t=abc`` for a link naming a service on this machine.

    The path and the query travel with the target: a viewer that keeps its own
    token in the URL is opened where it points, not at the service root.
    """
    parsed = urlsplit(parse_site_media(url) or url)
    if not parsed.hostname or parsed.hostname.lower() not in {h.strip("[]") for h in LOOPBACK_HOSTS}:
        return None
    port = parsed.port or (443 if parsed.scheme == "https" else 80)
    scheme = "https" if parsed.scheme == "https" else "http"
    host = "127.0.0.1" if parsed.hostname.lower() in {"localhost", "0.0.0.0"} else parsed.hostname
    query = f"?{parsed.query}" if parsed.query else ""
    return f"{scheme}://{host}:{port}{parsed.path}{query}"


def with_origin(url: str, origin: str) -> str:
    """Point a site link at the origin Telegram is allowed to open."""
    origin = origin.strip().rstrip("/")
    if not origin:
        return url
    parsed = urlsplit(url)
    replacement = urlsplit(origin)
    if replacement.scheme != "https":
        return url
    return urlunsplit((replacement.scheme, replacement.netloc, parsed.path, parsed.query, parsed.fragment))
