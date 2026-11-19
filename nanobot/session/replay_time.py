"""Attach persisted turn timestamps to the replay that is sent to the model.

Only the inference path uses this.  Session storage keeps the raw text, and
internal consumers (memory consolidation, WebUI replay, ``/history``) keep
calling :meth:`Session.get_history` untouched.

Only ``user`` turns are annotated.  Upstream annotated assistant turns too and
had to revert it (see commit ``311a7fe3``): a historical assistant reply that
carries the marker becomes an in-context example, and the model starts
prefixing its own answers with ``[Message Time: ...]``, leaking metadata to the
user.
"""

from __future__ import annotations

import re
from datetime import datetime
from datetime import timezone as dt_timezone
from typing import Any
from zoneinfo import ZoneInfo

MESSAGE_TIME_PREFIX = "[Message Time: {time}]\n"
MESSAGE_TIME_FORMAT = "%Y-%m-%d %H:%M"
_ALREADY_ANNOTATED = "[Message Time:"
MESSAGE_TIME_PREFIX_RE = re.compile(r"^\[Message Time: [^\]]+\]\n?")


def _to_target_zone(parsed: datetime, target_tz: str | None) -> datetime:
    """Convert a parsed timestamp into *target_tz* for display.

    Aware values convert directly.  Naive values were persisted in the host's
    local time; historically this host ran in UTC, so we anchor them to UTC and
    convert the same way.
    """
    if parsed.tzinfo is None:
        parsed = parsed.replace(tzinfo=dt_timezone.utc)
    if not target_tz:
        return parsed
    try:
        return parsed.astimezone(ZoneInfo(target_tz))
    except Exception:
        return parsed


def format_message_time(value: Any, target_tz: str | None = None) -> str | None:
    """Render a persisted ISO timestamp as ``YYYY-MM-DD HH:MM``.

    Timestamps are converted to *target_tz* (the agent timezone).  Unparsable-
    but-non-empty values fall back to their first 16 characters.
    """
    if not isinstance(value, str) or not value.strip():
        return None
    text = value.strip()
    try:
        parsed = datetime.fromisoformat(text)
    except ValueError:
        return text[:16].replace("T", " ") or None
    parsed = _to_target_zone(parsed, target_tz)
    return parsed.strftime(MESSAGE_TIME_FORMAT)


def annotate_user_turn(content: Any, timestamp: Any, target_tz: str | None = None) -> Any:
    """Prefix *content* with its time; non-string or unparsable input is returned as-is."""
    if not isinstance(content, str) or content.startswith(_ALREADY_ANNOTATED):
        return content
    rendered = format_message_time(timestamp, target_tz)
    if not rendered:
        return content
    return MESSAGE_TIME_PREFIX.format(time=rendered) + content


def strip_message_time_prefix(content: Any) -> Any:
    """Remove one leading time prefix; anything else is returned untouched.

    Session storage keeps the raw text plus the ``timestamp`` it was annotated
    from, so a stamp that only exists for the duration of one request is taken
    back out before the turn is persisted.
    """
    if isinstance(content, str):
        return MESSAGE_TIME_PREFIX_RE.sub("", content, count=1)
    return content


def annotate_user_message_times(
    messages: list[dict[str, Any]],
    timezone: str | None = None,
) -> list[dict[str, Any]]:
    """Return copies of *messages* with a time prefix on user turns.

    The ``timestamp`` key exposed by
    ``Session.get_history(..., expose_timestamps=True)`` is folded into the user
    content and removed, so the provider only ever sees standard message keys.
    """
    annotated: list[dict[str, Any]] = []
    for message in messages:
        entry = dict(message)
        timestamp = entry.pop("timestamp", None)
        content = entry.get("content")
        if entry.get("role") == "user":
            entry["content"] = annotate_user_turn(content, timestamp, timezone)
        annotated.append(entry)
    return annotated
