from __future__ import annotations

import json
from collections.abc import Iterable
from typing import TYPE_CHECKING, Any, cast

from nanobot.agent.tools.base import Tool, ToolResult
from nanobot.agent.tools.context import ContextAware, current_request_context
from nanobot.agent.tools.tool_search import (
    TOOL_SEARCH_NAME,
    DeferredToolSet,
    ToolSearchTool,
)

if TYPE_CHECKING:
    from nanobot.runtime_context import RuntimeContextProvider

_ERROR_HINT = (
    "\n\n[Consider this result in the context of the user's goal "
    "and decide whether and how to proceed.]"
)


def with_tool_error_hint(payload: str) -> str:
    """Append tool error guidance exactly once."""
    if payload.endswith(_ERROR_HINT):
        return payload
    return payload + _ERROR_HINT


def is_tool_error_result(result: Any) -> bool:
    return isinstance(result, ToolResult) and result.is_error


class ToolRegistry:
    """
    Registry for agent tools.

    Allows dynamic registration and execution of tools.
    """

    def __init__(self):
        self._tools: dict[str, Tool] = {}
        self._cached_definitions: list[dict[str, Any]] | None = None
        self._deferred: DeferredToolSet | None = None
        self._deferred_active: set[str] = set()
        self._defer_new_tools = False

    def register(self, tool: Tool) -> None:
        """Register a tool."""
        self._tools[tool.name] = tool
        self._cached_definitions = None

    def unregister(self, name: str) -> None:
        """Unregister a tool by name."""
        self._tools.pop(name, None)
        self._cached_definitions = None

    @property
    def deferred(self) -> DeferredToolSet | None:
        return self._deferred

    @property
    def defer_new_tools(self) -> bool:
        """Whether MCP connection code should defer its tools instead of registering."""
        return self._defer_new_tools

    def set_defer_new_tools(self, enabled: bool) -> None:
        self._defer_new_tools = enabled

    def attach_deferred(self, deferred: DeferredToolSet | None) -> DeferredToolSet:
        """Serve deferred tools through this registry (shared, not copied)."""
        if deferred is not None and self._deferred is not deferred:
            if self._deferred is not None:
                self._deferred.detach(self)
            deferred.attach(self)
            self._deferred = deferred
        if self._deferred is None:
            self._deferred = DeferredToolSet()
            self._deferred.attach(self)
        self._cached_definitions = None
        return self._deferred

    def add_deferred(
        self, tool: Tool, *, server: str, server_description: str = "",
    ) -> Tool:
        """Keep a tool out of the prompt until ``tool_search`` loads it."""
        deferred = self.attach_deferred(self._deferred)
        deferred.add(tool, server=server, server_description=server_description)
        if not self.has(TOOL_SEARCH_NAME):
            self.register(ToolSearchTool(self))
        self._cached_definitions = None
        return tool

    def register_mcp_tool(
        self,
        tool: Tool,
        *,
        server: str,
        server_description: str = "",
        eager: bool = False,
    ) -> Tool:
        """Register a connected MCP tool according to the lazy-MCP policy."""
        if not self._defer_new_tools:
            self.register(tool)
            return tool
        deferred = self.attach_deferred(self._deferred)
        if eager:
            deferred.add_eager(tool, server=server, server_description=server_description)
            self.register(tool)
            return tool
        deferred.add(tool, server=server, server_description=server_description)
        if not self.has(TOOL_SEARCH_NAME):
            self.register(ToolSearchTool(self))
        self._cached_definitions = None
        return tool

    def remove_deferred_server(self, server: str) -> int:
        if self._deferred is None:
            return 0
        removed = self._deferred.remove_server(server)
        if removed:
            self._deferred_active &= set(self._deferred.names())
            self._cached_definitions = None
        return removed

    def invalidate_definitions(self) -> None:
        """Drop the cached definitions after deferred activation changes."""
        self._cached_definitions = None

    def catalog_text(self) -> str:
        return self._deferred.catalog() if self._deferred is not None else ""

    @property
    def active_deferred_names(self) -> list[str]:
        return sorted(self._deferred_active)

    def activate_deferred(self, names: Iterable[str]) -> list[Tool]:
        """Load the given deferred tools into this registry's own set."""
        deferred = self._deferred
        if deferred is None:
            return []
        chosen: list[Tool] = []
        for name in names:
            tool = deferred.get(name)
            if tool is None:
                continue
            chosen.append(tool)
            self._deferred_active.add(name)
        if not chosen:
            return []
        self._cached_definitions = None
        return chosen

    def deferred_view(self, active: Iterable[str] = ()) -> "ToolRegistry":
        """Return a per-turn registry with this session's loaded tools."""
        deferred = self._deferred
        if deferred is None:
            return self
        view = ToolRegistry()
        view._tools = dict(self._tools)
        view._tools.pop(TOOL_SEARCH_NAME, None)
        view.attach_deferred(deferred)
        view._deferred_active = {
            name for name in active if deferred.get(name) is not None
        }
        view.register(ToolSearchTool(view))
        return view

    def adopt_deferred_state(self, source: "ToolRegistry") -> None:
        """Mirror another registry's deferred catalog and loaded set."""
        if source._deferred is None:
            return
        self.attach_deferred(source._deferred)
        self._deferred_active = set(source._deferred_active)
        if TOOL_SEARCH_NAME in self._tools:
            self.register(ToolSearchTool(self))
        self._cached_definitions = None

    def get(self, name: str) -> Tool | None:
        """Get a tool by name, including a deferred tool loaded by this registry."""
        tool = self._tools.get(name)
        if tool is None and self._deferred is not None and name in self._deferred_active:
            tool = self._deferred.get(name)
        return tool

    def lookup(self, name: str) -> Tool | None:
        """Get a tool by name, loaded or not (deferred tools included)."""
        tool = self._tools.get(name)
        if tool is None and self._deferred is not None:
            tool = self._deferred.get(name)
        return tool

    def get_runtime_context_providers(self) -> list[RuntimeContextProvider]:
        """Return tool-owned providers in stable tool-name order."""
        providers: list[RuntimeContextProvider] = []
        for name in sorted(self._tools):
            provider = self._tools[name].runtime_context_provider()
            if provider is not None:
                providers.append(provider)
        return providers

    @staticmethod
    def _lookup_key(name: str) -> str:
        """Normalize names for suggestions only; never for execution."""
        return "".join(ch.lower() for ch in name if ch.isalnum())

    def _suggest_name(self, name: str) -> str | None:
        key = self._lookup_key(str(name or ""))
        if not key:
            return None
        matches = [
            registered
            for registered in self._tools
            if self._lookup_key(registered) == key
        ]
        if len(matches) == 1:
            return matches[0]
        return None

    def has(self, name: str) -> bool:
        """Check if a tool is registered."""
        return self.get(name) is not None

    @staticmethod
    def _schema_name(schema: dict[str, Any]) -> str:
        """Extract a normalized tool name from either OpenAI or flat schemas."""
        fn = schema.get("function")
        if isinstance(fn, dict):
            name = cast(dict[str, Any], fn).get("name")
            if isinstance(name, str):
                return name
        name = schema.get("name")
        return name if isinstance(name, str) else ""

    def get_definitions(self) -> list[dict[str, Any]]:
        """Get tool definitions with stable ordering for cache-friendly prompts.

        Built-in tools are sorted first as a stable prefix, then MCP tools are
        sorted and appended. The result is cached until the next
        register/unregister call.
        """
        if self._cached_definitions is None:
            definitions = [tool.to_schema() for tool in self._tools.values()]
            builtins: list[dict[str, Any]] = []
            mcp_tools: list[dict[str, Any]] = []
            for schema in definitions:
                name = self._schema_name(schema)
                if name.startswith("mcp_"):
                    mcp_tools.append(schema)
                else:
                    builtins.append(schema)

            builtins.sort(key=self._schema_name)
            mcp_tools.sort(key=self._schema_name)
            if self._deferred is not None:
                mcp_tools.extend(
                    sorted(
                        (tool.to_schema() for tool in self._deferred.tools_for(self._deferred_active)),
                        key=self._schema_name,
                    )
                )
            self._cached_definitions = builtins + mcp_tools

        return self._cached_definitions

    def prepare_call(
        self,
        name: str,
        params: Any,
    ) -> tuple[Tool | None, Any, str | None]:
        """Resolve and validate one tool call without changing argument values."""
        tool = self.get(name)
        if not tool:
            suggestion = self._suggest_name(str(name))
            hint = f" Did you mean '{suggestion}'? Tool names must match exactly." if suggestion else ""
            return None, params, (
                ToolResult.error(
                    f"Error: Tool '{name}' not found.{hint} Available: {', '.join(self.tool_names)}"
                )
            )
        # Compatibility for external tools that still implement the legacy
        # setter protocol. Built-ins read the authoritative ContextVar
        # directly and never copy routing state.
        if isinstance(tool, ContextAware) and (ctx := current_request_context()) is not None:
            tool.set_context(ctx)

        params = self._coerce_params(tool, params)
        if not isinstance(params, dict):
            return tool, params, (
                ToolResult.error(
                    f"Error: Tool '{name}' parameters must be a JSON object, got "
                    f"{type(params).__name__}. Use named parameters like "
                    'tool_name(param1="value1", param2="value2") matching the tool schema.'
                )
            )

        arguments = cast(dict[str, Any], params)
        errors = tool.validate_params(arguments)
        if errors:
            return tool, arguments, (
                ToolResult.error(f"Error: Invalid parameters for tool '{name}': " + "; ".join(errors))
            )
        return tool, arguments, None

    @classmethod
    def _coerce_argument_value(cls, value: Any) -> Any:
        if value is None:
            return {}
        if not isinstance(value, str):
            return value

        stripped = value.strip()
        if not stripped:
            return {}

        if not stripped.startswith(("{", "[")):
            return value

        try:
            parsed = json.loads(stripped)
        except Exception:
            return value

        return parsed

    @classmethod
    def _coerce_params(cls, tool: Tool, params: Any) -> Any:
        params = cls._coerce_argument_value(params)
        return cls._unwrap_arguments_payload(tool, params)

    @classmethod
    def _unwrap_arguments_payload(cls, tool: Tool, params: Any) -> Any:
        if not isinstance(params, dict):
            return params
        arguments_payload = cast(dict[str, Any], params)
        if set(arguments_payload) != {"arguments"}:
            return arguments_payload
        properties = (tool.parameters or {}).get("properties", {})
        if isinstance(properties, dict) and "arguments" in properties:
            return arguments_payload
        return cls._coerce_argument_value(arguments_payload.get("arguments"))

    async def execute(self, name: str, params: Any) -> Any:
        """Execute a tool by name with given parameters."""
        tool, params, error = self.prepare_call(name, params)
        if error:
            return ToolResult.error(with_tool_error_hint(str(error)))

        try:
            assert tool is not None  # guarded by prepare_call()
            result = await tool.execute(**params)
            if is_tool_error_result(result):
                return ToolResult.error(
                    with_tool_error_hint(str(result)),
                    error_code=result.error_code if isinstance(result, ToolResult) else None,
                )
            return result
        except Exception as e:
            return ToolResult.error(with_tool_error_hint(f"Error executing {name}: {str(e)}"))

    @property
    def tool_names(self) -> list[str]:
        """Get list of registered tool names."""
        return list(self._tools.keys())

    def all_tool_names(self) -> list[str]:
        """Registered names plus deferred names not loaded yet."""
        names = list(self._tools)
        if self._deferred is not None:
            names.extend(self._deferred.names())
        return names

    def __len__(self) -> int:
        return len(self._tools)

    def __contains__(self, name: str) -> bool:
        return self.has(name)
