"""Let the agent give the saved WebUI chat it is answering a short sidebar title."""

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
    """Rename the saved WebUI chat this turn belongs to."""

    def __init__(self, sessions: SessionManager | None, bus: MessageBus | None = None) -> None:
        self._sessions = sessions
        self._bus = bus

    @property
    def name(self) -> str:
        return "rename_session"

    @property
    def description(self) -> str:
        return (
            "Set a short title for the current saved WebUI chat, shown in its sidebar. "
            "Use the user's language; call it once the main task is clear."
        )

    @classmethod
    def enabled(cls, ctx: Any) -> bool:
        return ctx.sessions is not None

    @classmethod
    def create(cls, ctx: Any) -> Tool:
        return cls(ctx.sessions, getattr(ctx, "bus", None))

    async def execute(self, **kwargs: Any) -> str | ToolResult:
        request = current_request_context()
        if self._sessions is None or request is None or request.channel != "websocket":
            return ToolResult.error("Rename is only available in a saved WebUI chat.")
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
        if changed and self._bus is not None:
            await self._bus.publish_outbound(outbound_message_for_event(
                channel=request.channel,
                chat_id=request.chat_id,
                event=SessionUpdatedEvent(scope="metadata"),
                metadata=request.metadata,
            ))
        return "Title updated." if changed else "Title unchanged."
