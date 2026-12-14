"""Let the agent give the saved chat it is answering a short title."""

from __future__ import annotations

import unicodedata
from typing import Any

from nanobot.agent.tools.base import Tool, ToolResult, tool_parameters
from nanobot.agent.tools.context import current_request_context
from nanobot.agent.tools.schema import StringSchema, tool_parameters_schema
from nanobot.bus.outbound_events import SessionUpdatedEvent, outbound_message_for_event
from nanobot.bus.queue import MessageBus
from nanobot.session.manager import SessionManager
from nanobot.session.sqlite_store import SessionConflictError
from nanobot.utils.helpers import strip_think

TITLE_MAX_CHARS = 60
_FORBIDDEN_CATEGORIES = frozenset({"Cc", "Cs", "Zl", "Zp"})
_BIDI_CONTROLS = frozenset("\u200e\u200f\u202a\u202b\u202c\u202d\u202e\u2066\u2067\u2068\u2069")


def normalize_title(raw: object) -> str | None:
    """A single-line, bounded title, or None when the value cannot be one."""
    if not isinstance(raw, str):
        return None
    if any(ch in _BIDI_CONTROLS or unicodedata.category(ch) in _FORBIDDEN_CATEGORIES for ch in raw):
        return None
    title = " ".join(strip_think(raw).split())
    if not title or len(title) > TITLE_MAX_CHARS:
        return None
    return title


@tool_parameters(
    tool_parameters_schema(
        title=StringSchema(
            "Short sidebar title for the current chat, in the user's language.",
            min_length=1,
            max_length=TITLE_MAX_CHARS,
        ),
        required=["title"],
    ),
)
class RenameSessionTool(Tool):
    """Rename the saved chat this turn belongs to."""

    def __init__(self, sessions: SessionManager | None, bus: MessageBus | None = None) -> None:
        self._sessions = sessions
        self._bus = bus

    @property
    def name(self) -> str:
        return "rename_session"

    @property
    def description(self) -> str:
        return (
            "Set a short title for the chat this turn belongs to, shown in the WebUI sidebar. "
            "Chats that have a name of their own (a Telegram forum topic, a group) carry it there too. "
            "Use the user's language; call it once the main task is clear."
        )

    @classmethod
    def enabled(cls, ctx: Any) -> bool:
        return ctx.sessions is not None

    @classmethod
    def create(cls, ctx: Any) -> Tool:
        return cls(ctx.sessions, getattr(ctx, "bus", None))

    async def _channel_note(self, request: Any, session_key: str, title: str) -> str | None:
        """Let the adapter that owns this chat mirror the title, if it can."""
        manager = getattr(self._bus, "channel_manager", None) if self._bus is not None else None
        get_channel = getattr(manager, "get_channel", None)
        if not callable(get_channel):
            return None
        channel = get_channel(request.channel)
        apply_title = getattr(channel, "apply_session_title", None)
        if not callable(apply_title):
            return None
        try:
            note = await apply_title(
                chat_id=request.chat_id,
                session_key=session_key,
                title=title,
                metadata=request.metadata,
            )
        except Exception as exc:
            return f"The channel could not take the title: {exc}"
        return note if isinstance(note, str) and note else None

    async def execute(self, **kwargs: Any) -> str | ToolResult:
        request = current_request_context()
        if self._sessions is None or request is None:
            return ToolResult.error("Rename needs a live chat session.")
        key = request.session_key
        if not key or not request.persist_session:
            return ToolResult.error("Rename needs the saved chat this turn belongs to.")
        title = normalize_title(kwargs.get("title"))
        if title is None:
            return ToolResult.error("Use a non-empty single-line title of at most 60 characters.")

        def change(metadata: dict[str, Any]) -> bool:
            if metadata.get("title") == title:
                return False
            metadata["title"] = title
            return True

        try:
            changed, _ = await self._sessions.state.mutate_metadata(
                key, change, expected_generation=request.session_generation,
            )
        except SessionConflictError:
            return ToolResult.error("The chat changed while renaming; try again.")
        if changed and self._bus is not None and request.channel == "websocket":
            await self._bus.publish_outbound(outbound_message_for_event(
                channel=request.channel,
                chat_id=request.chat_id,
                event=SessionUpdatedEvent(scope="metadata"),
                metadata=request.metadata,
            ))
        if not changed:
            return "Title unchanged."
        note = await self._channel_note(request, key, title)
        return f"Title updated. {note}" if note else "Title updated."
