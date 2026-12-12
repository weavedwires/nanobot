"""Which machine the agent's file and shell tools currently talk to."""

from __future__ import annotations

import threading

LOCAL = "local"

_ACTIVE: dict[str, str] = {}
_LOCK = threading.Lock()


def _key(session_key: str | None) -> str:
    return session_key or ""


def active(session_key: str | None) -> str:
    with _LOCK:
        return _ACTIVE.get(_key(session_key), LOCAL)


def select(session_key: str | None, name: str) -> None:
    with _LOCK:
        _ACTIVE[_key(session_key)] = name


def clear(session_key: str | None) -> None:
    with _LOCK:
        _ACTIVE.pop(_key(session_key), None)


def clear_all() -> None:
    with _LOCK:
        _ACTIVE.clear()
