"""Durable Telegram chat transcript used by the ``<n> <query>`` prefix.

Every message the bot can see in a group (its own replies included) lands in a
small SQLite table. The table is never pruned on purpose: a busy day of chatter
must stay summarizable, and the model's context is far cheaper than losing data.
"""

from __future__ import annotations

import sqlite3
import threading
import time
from datetime import datetime
from pathlib import Path
from typing import Any

from loguru import logger

from nanobot.config.paths import get_data_dir

_SCHEMA = """
CREATE TABLE IF NOT EXISTS messages (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    chat_id INTEGER NOT NULL,
    message_id INTEGER NOT NULL,
    sender TEXT NOT NULL DEFAULT '',
    text TEXT NOT NULL DEFAULT '',
    is_bot INTEGER NOT NULL DEFAULT 0,
    ts INTEGER NOT NULL DEFAULT 0,
    UNIQUE (chat_id, message_id)
);
CREATE INDEX IF NOT EXISTS idx_messages_chat ON messages (chat_id, id);
"""


def default_history_path() -> Path:
    return Path(get_data_dir()) / "telegram_history.sqlite3"


def _coerce_ts(value: Any) -> int:
    """Normalize a Telegram date (datetime, epoch numbers, junk) to an epoch."""
    if isinstance(value, datetime):
        return int(value.timestamp())
    try:
        return int(value)
    except (TypeError, ValueError):
        return int(time.time())


class TelegramHistoryStore:
    """Append-only per-chat transcript backed by SQLite."""

    def __init__(self, path: str | Path | None = None) -> None:
        self.path = Path(path) if path else default_history_path()
        self._lock = threading.Lock()
        self._conn: sqlite3.Connection | None = None
        try:
            self._connect()
        except sqlite3.Error as e:  # pragma: no cover - defensive
            logger.warning("Telegram history store unavailable at {}: {}", self.path, e)
            self._conn = None

    def _connect(self) -> None:
        self.path.parent.mkdir(parents=True, exist_ok=True)
        conn = sqlite3.connect(str(self.path), check_same_thread=False)
        conn.execute("PRAGMA journal_mode=WAL")
        conn.execute("PRAGMA synchronous=NORMAL")
        conn.executescript(_SCHEMA)
        conn.commit()
        self._conn = conn

    def close(self) -> None:
        with self._lock:
            if self._conn is not None:
                self._conn.close()
                self._conn = None

    def record(
        self,
        *,
        chat_id: int | str,
        message_id: int,
        text: str,
        sender: str = "",
        is_bot: bool = False,
        ts: Any = None,
    ) -> None:
        """Store one message; re-recording the same id updates the text in place."""
        if not text:
            return
        conn = self._conn
        if conn is None:
            return
        with self._lock:
            try:
                conn.execute(
                    "INSERT INTO messages (chat_id, message_id, sender, text, is_bot, ts) "
                    "VALUES (?, ?, ?, ?, ?, ?) "
                    "ON CONFLICT(chat_id, message_id) DO UPDATE SET "
                    "text=excluded.text, sender=excluded.sender, is_bot=excluded.is_bot",
                    (
                        int(chat_id),
                        int(message_id),
                        sender or "",
                        text,
                        1 if is_bot else 0,
                        _coerce_ts(ts),
                    ),
                )
                conn.commit()
            except (sqlite3.Error, ValueError) as e:  # pragma: no cover - I/O guard
                logger.warning("Could not store Telegram message {}@{}: {}", chat_id, message_id, e)

    def update_text(self, *, chat_id: int | str, message_id: int, text: str) -> None:
        """Replace a previously stored message body (streaming edits)."""
        if not text:
            return
        conn = self._conn
        if conn is None:
            return
        with self._lock:
            try:
                conn.execute(
                    "UPDATE messages SET text=? WHERE chat_id=? AND message_id=?",
                    (text, int(chat_id), int(message_id)),
                )
                conn.commit()
            except (sqlite3.Error, ValueError) as e:  # pragma: no cover - I/O guard
                logger.warning("Could not update Telegram message {}@{}: {}", chat_id, message_id, e)

    def recent(self, chat_id: int | str, count: int) -> list[tuple[str, str]]:
        """Return up to *count* most recent ``(sender, text)`` pairs, oldest first."""
        conn = self._conn
        if conn is None or count <= 0:
            return []
        with self._lock:
            try:
                rows = conn.execute(
                    "SELECT sender, text FROM messages WHERE chat_id=? "
                    "ORDER BY id DESC LIMIT ?",
                    (int(chat_id), int(count)),
                ).fetchall()
            except (sqlite3.Error, ValueError) as e:  # pragma: no cover - I/O guard
                logger.warning("Could not read Telegram history for {}: {}", chat_id, e)
                return []
        return [(str(sender), str(text)) for sender, text in reversed(rows)]

    def stats(self) -> dict[str, Any]:
        """Diagnostics for /status style introspection."""
        conn = self._conn
        if conn is None:
            return {"available": False, "path": str(self.path), "messages": 0, "chats": 0}
        with self._lock:
            row = conn.execute("SELECT COUNT(*), COUNT(DISTINCT chat_id) FROM messages").fetchone()
        return {
            "available": True,
            "path": str(self.path),
            "messages": int(row[0]) if row else 0,
            "chats": int(row[1]) if row else 0,
        }
