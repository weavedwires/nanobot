"""Deferred MCP tool catalog and the ``tool_search`` meta-tool.

A large MCP setup registers hundreds of tools, and their JSON schemas consume
the prompt before the first user turn. With ``tools.mcpLazyTools`` enabled the
wrappers stay in a :class:`DeferredToolSet`: only a short catalog of server
descriptions reaches the prompt, and ``tool_search`` loads the schemas of the
tools matching a query, which the next model request sends as ordinary tool
definitions.
"""

from __future__ import annotations

import math
import re
import weakref
from collections import Counter
from collections.abc import Iterable, Mapping, Sequence
from typing import TYPE_CHECKING, Any, Protocol, cast, runtime_checkable

from nanobot.agent.tools.base import Tool, ToolResult, tool_parameters
from nanobot.agent.tools.schema import IntegerSchema, StringSchema, tool_parameters_schema

if TYPE_CHECKING:
    from nanobot.agent.tools.registry import ToolRegistry

TOOL_SEARCH_NAME = "tool_search"
DEFAULT_SEARCH_LIMIT = 5
MAX_SEARCH_LIMIT = 20

_WORD_RE = re.compile(r"[^\W_]+", re.UNICODE)
_SEARCH_RESULT_RE = re.compile(r"^- ([A-Za-z0-9_-]+) \(", re.MULTILINE)
_NAME_WEIGHT = 1.5
_SERVER_TERM_WEIGHT = 0.8
_PHRASE_WEIGHT = 6.0
_BM25_K1 = 1.2
_BM25_B = 0.75


@runtime_checkable
class _DefinitionHolder(Protocol):
    """A registry whose cached tool definitions must be rebuilt."""

    def invalidate_definitions(self) -> None: ...


def search_words(text: str) -> list[str]:
    """Split text into lowercase word tokens, keeping names in any script."""
    return [word for word in _WORD_RE.findall(text.lower()) if len(word) > 1 or word.isdigit()]


def active_names_from_history(messages: Sequence[Mapping[str, Any]]) -> list[str]:
    """MCP tools this chat already loaded, read from its own history.

    The history is the single source of truth: a completed tool_search round
    names its tools in the tool result, so a restart, a fork or a compaction
    that dropped those messages all agree with what the model can still see.
    """
    search_calls: set[str] = set()
    loaded: set[str] = set()
    for message in messages:
        role = message.get("role")
        if role == "assistant":
            for call in cast(Iterable[Any], message.get("tool_calls") or ()):
                if not isinstance(call, Mapping):
                    continue
                function = call.get("function")
                name = function.get("name") if isinstance(function, Mapping) else call.get("name")
                if name == TOOL_SEARCH_NAME and isinstance(call.get("id"), str):
                    search_calls.add(cast(str, call["id"]))
        elif role == "tool" and message.get("tool_call_id") in search_calls:
            loaded.update(_SEARCH_RESULT_RE.findall(_content_text(message.get("content"))))
    return sorted(loaded)


def _content_text(content: Any) -> str:
    if isinstance(content, str):
        return content
    if isinstance(content, list):
        return "\n".join(
            block.get("text", "") if isinstance(block, dict) else str(block)
            for block in cast(list[Any], content)
        )
    return ""


class DeferredToolSet:
    """Registered-but-unloaded tools plus the catalog that makes them findable."""

    def __init__(self) -> None:
        self._tools: dict[str, Tool] = {}
        self._server_of: dict[str, str] = {}
        self._server_tools: dict[str, list[str]] = {}
        self._server_descriptions: dict[str, str] = {}
        self._server_terms: dict[str, set[str]] = {}
        self._term_counts: dict[str, Counter[str]] = {}
        self._name_terms: dict[str, set[str]] = {}
        self._lengths: dict[str, int] = {}
        self._postings: dict[str, set[str]] = {}
        self._eager_servers: set[str] = set()
        self._holders: weakref.WeakSet[Any] = weakref.WeakSet()

    def __len__(self) -> int:
        return len(self._tools)

    def __bool__(self) -> bool:
        return bool(self._tools)

    def add(self, tool: Tool, *, server: str, server_description: str = "") -> None:
        name = tool.name
        self._tools[name] = tool
        self._server_of[name] = server
        self._server_tools.setdefault(server, []).append(name)
        description = " ".join(server_description.split())
        if description:
            self._server_descriptions[server] = description
            self._server_terms[server] = set(search_words(description))
        counts = Counter(search_words(name) + search_words(tool.description))
        self._term_counts[name] = counts
        self._name_terms[name] = set(search_words(name))
        self._lengths[name] = max(1, sum(counts.values()))
        for term in counts:
            self._postings.setdefault(term, set()).add(name)
        for term in self._server_terms.get(server, ()):
            self._postings.setdefault(term, set()).add(name)

    def add_eager(self, tool: Tool, *, server: str, server_description: str = "") -> None:
        """List an always-loaded server in the catalog; its tool is registered normally."""
        self._server_tools.setdefault(server, []).append(tool.name)
        self._eager_servers.add(server)
        description = " ".join(server_description.split())
        if description:
            self._server_descriptions[server] = description
            self._server_terms[server] = set(search_words(description))

    def remove_server(self, server: str) -> int:
        names = self._server_tools.pop(server, [])
        if server in self._eager_servers:
            self._eager_servers.discard(server)
            self._server_descriptions.pop(server, None)
            self._server_terms.pop(server, None)
            return len(names)
        server_terms = self._server_terms.get(server, set())
        for name in names:
            self._tools.pop(name, None)
            self._server_of.pop(name, None)
            for term in [*self._term_counts.pop(name, {}), *server_terms]:
                posting = self._postings.get(term)
                if posting is not None:
                    posting.discard(name)
                    if not posting:
                        self._postings.pop(term, None)
            self._name_terms.pop(name, None)
            self._lengths.pop(name, None)
        self._server_descriptions.pop(server, None)
        self._server_terms.pop(server, None)
        if names:
            self._invalidate()
        return len(names)

    def server_description(self, server: str) -> str:
        return self._server_descriptions.get(server, "")

    def attach(self, holder: _DefinitionHolder) -> None:
        self._holders.add(holder)

    def detach(self, holder: _DefinitionHolder) -> None:
        self._holders.discard(holder)

    def names(self) -> list[str]:
        return sorted(self._tools)

    def servers(self) -> list[str]:
        return sorted(set(self._server_tools) - self._eager_servers)

    def server_of(self, name: str) -> str:
        return self._server_of.get(name, "")

    def tools(self) -> list[Tool]:
        return [self._tools[name] for name in sorted(self._tools)]

    def tools_for(self, names: Iterable[str]) -> list[Tool]:
        return [self._tools[name] for name in sorted(set(names)) if name in self._tools]

    def get(self, name: str) -> Tool | None:
        return self._tools.get(name)

    def _invalidate(self) -> None:
        for holder in list(self._holders):
            holder.invalidate_definitions()

    def catalog(self) -> str:
        """Catalog of connected servers: always-loaded ones and deferred ones.

        Deliberately independent of what is already loaded: the catalog sits in
        the system prompt, and changing it would invalidate the prompt cache on
        every search.
        """
        eager_lines: list[str] = []
        deferred_lines: list[str] = []
        for server in sorted(self._server_tools):
            names = self._server_tools[server]
            line = self._catalog_line(server, names)
            if server in self._eager_servers:
                eager_lines.append(line)
            else:
                deferred_lines.append(line)
        sections: list[str] = []
        if eager_lines:
            sections.append(
                "Loaded at startup — call these tools directly:\n" + "\n".join(eager_lines)
            )
        if deferred_lines:
            sections.append(
                "Not loaded — call `tool_search` with a short description of what you need "
                "(e.g. \"read a file in Nextcloud\", \"create a Telegram bot in n8n\"); it "
                "returns the matching tools and loads their definitions, so you can call them "
                "directly on your next step. Do not guess tool names — search first.\n"
                + "\n".join(deferred_lines)
            )
        return "\n\n".join(sections)

    def _catalog_line(self, server: str, names: list[str]) -> str:
        count = f"{len(names)} tools"
        description = self._server_descriptions.get(server, "")
        if description:
            return f"- **{server}** ({count}) — {description}"
        short = ", ".join(sorted(self._short_name(server, name) for name in names))
        return f"- **{server}** ({count}): {short}"

    @staticmethod
    def _short_name(server: str, name: str) -> str:
        for prefix in (f"mcp_{server}_resource_", f"mcp_{server}_prompt_", f"mcp_{server}_"):
            if name.startswith(prefix):
                return name[len(prefix):]
        return name

    def search(self, query: str, limit: int = DEFAULT_SEARCH_LIMIT) -> list[Tool]:
        """Rank deferred tools against a free-text query with BM25."""
        terms = list(dict.fromkeys(search_words(query)))
        if not terms or not self._tools:
            return []
        limit = max(1, min(limit, MAX_SEARCH_LIMIT))
        total = len(self._tools)
        average_length = sum(self._lengths.values()) / total
        phrase = " ".join(query.lower().split())

        scores: dict[str, float] = {}
        for name, counts in self._term_counts.items():
            length = self._lengths[name]
            server = self._server_of[name]
            server_terms = self._server_terms.get(server, set())
            score = 0.0
            for term in terms:
                document_frequency = len(self._postings.get(term, ()))
                idf = math.log(1 + (total - document_frequency + 0.5) / (document_frequency + 0.5))
                frequency = counts.get(term, 0)
                if frequency:
                    norm = _BM25_K1 * (1 - _BM25_B + _BM25_B * length / average_length)
                    score += idf * frequency * (_BM25_K1 + 1) / (frequency + norm)
                    if term in self._name_terms[name]:
                        score += idf * _NAME_WEIGHT
                if term in server_terms:
                    score += idf * _SERVER_TERM_WEIGHT
            if score <= 0:
                continue
            tool = self._tools[name]
            description = self._server_descriptions.get(server, "")
            haystack = f"{name} {tool.description} {description}".lower()
            if len(phrase) > 2 and phrase in haystack:
                score += _PHRASE_WEIGHT
            scores[name] = score

        ranked = sorted(scores.items(), key=lambda item: (-item[1], item[0]))
        return [self._tools[name] for name, _ in ranked[:limit]]


@tool_parameters(
    tool_parameters_schema(
        query=StringSchema(
            "What you want to do, in plain words (e.g. 'upload a file to Nextcloud', "
            "'create a Telegram bot in n8n').",
            min_length=1,
            max_length=300,
        ),
        limit=IntegerSchema(
            description=f"Maximum number of tools to load (default {DEFAULT_SEARCH_LIMIT}).",
            minimum=1,
            maximum=MAX_SEARCH_LIMIT,
        ),
        required=["query"],
    ),
)
class ToolSearchTool(Tool):
    """Find deferred MCP tools and load their schemas on demand."""

    _plugin_discoverable = False

    def __init__(self, registry: "ToolRegistry") -> None:
        self._registry = registry

    @property
    def name(self) -> str:
        return TOOL_SEARCH_NAME

    @property
    def description(self) -> str:
        return (
            "Search the deferred MCP tool catalog. MCP tools are connected but their schemas "
            "are not loaded; searching by what you need to do returns the matching tools and "
            "loads their full definitions, so they can be called directly in your next step. "
            "Search again with different words if the first result does not fit."
        )

    async def execute(self, **kwargs: Any) -> str | ToolResult:
        query = kwargs.get("query")
        if not isinstance(query, str) or not query.strip():
            return ToolResult.error("Search needs a short description of the task.")
        raw_limit = kwargs.get("limit")
        try:
            limit = int(raw_limit) if raw_limit is not None else DEFAULT_SEARCH_LIMIT
        except (TypeError, ValueError):
            limit = DEFAULT_SEARCH_LIMIT

        deferred = self._registry.deferred
        if deferred is None:
            return "No deferred MCP tools are configured."
        found = deferred.search(query, limit)
        if not found:
            return (
                f"No deferred tool matched {query!r}. Connected servers: "
                f"{', '.join(deferred.servers()) or '(none)'}. "
                "Try other words, or answer without those tools."
            )
        self._registry.activate_deferred(tool.name for tool in found)
        lines = [
            f"- {tool.name} ({deferred.server_of(tool.name) or '?'}): "
            f"{_one_line(tool.description)}"
            for tool in found
        ]
        return (
            "Loaded tool definitions (available as regular tools from now on):\n"
            + "\n".join(lines)
        )


def _one_line(text: str, limit: int = 160) -> str:
    collapsed = " ".join(text.split())
    return collapsed if len(collapsed) <= limit else collapsed[: limit - 1].rstrip() + "…"
