"""`change_computer` and the routing that sends file and shell tools to it."""

from __future__ import annotations

from typing import Any

from nanobot.agent.tools.base import Tool, ToolResult, tool_parameters
from nanobot.agent.tools.context import ToolContext, current_request_context
from nanobot.agent.tools.registry import ToolRegistry
from nanobot.computer import state
from nanobot.computer.client import ComputerUnreachableError
from nanobot.computer.registry import ComputerRegistry
from nanobot.computer.state import LOCAL
from nanobot.computer.watch import ReachabilityWatcher

COMPUTER_ROUTED_TOOLS: frozenset[str] = frozenset(
    {
        "exec",
        "read_file",
        "write_file",
        "edit_file",
        "apply_patch",
        "list_dir",
        "grep",
        "find_files",
    }
)


@tool_parameters(
    {
        "type": "object",
        "properties": {
            "computer": {
                "type": "string",
                "description": "Machine to work on: 'local' or a name configured under tools.computers. "
                "Omit it to report the current one.",
            }
        },
    }
)
class ChangeComputerTool(Tool):
    """Switch which machine the file and shell tools operate on."""

    def __init__(self, registry: ComputerRegistry) -> None:
        self._registry = registry

    @property
    def registry(self) -> ComputerRegistry:
        return self._registry

    @property
    def name(self) -> str:
        return "change_computer"

    @property
    def description(self) -> str:
        names = ", ".join(self._registry.names())
        return (
            "Switch the machine that read_file, write_file, edit_file, apply_patch, list_dir, "
            "grep, find_files and exec work on. The choice stays for this conversation until you "
            "change it again, and it is reset to local when the conversation is reset or compacted. "
            f"Reachability is checked before switching. Known machines: {names}."
        )

    @classmethod
    def enabled(cls, ctx: ToolContext) -> bool:
        return bool(ctx.config.computers)

    @classmethod
    def create(cls, ctx: ToolContext) -> Tool:
        return cls(ComputerRegistry.from_tools_config(ctx.config))

    def runtime_context_provider(self):
        return self._provide_runtime_context

    async def _provide_runtime_context(self, request: Any):
        from nanobot.runtime_context import RuntimeContextBlock

        session_key = getattr(request, "session_key", None)
        active = state.active(session_key)
        details = (
            "All file and shell tools (read_file, write_file, edit_file, apply_patch, list_dir, "
            "grep, find_files, exec) run on the current computer, not necessarily on this host. "
            "Saying 'this machine' or 'the server' means the current computer."
        )
        return RuntimeContextBlock(source="computer", content=f"Current computer: {active}. {details}")

    async def execute(self, **kwargs: Any) -> Any:
        ctx = current_request_context()
        session_key = ctx.session_key if ctx else None
        wanted = str(kwargs.get("computer") or "").strip()
        if not wanted:
            return ToolResult(f"computer: {state.active(session_key)}")
        if wanted == LOCAL:
            state.select(session_key, LOCAL)
            return ToolResult(f"computer: {LOCAL}")
        try:
            await self._registry.require_reachable(wanted)
        except ComputerUnreachableError as exc:
            return ToolResult.error(
                f"cannot switch to {wanted}: {exc}. Current computer is "
                f"{state.active(session_key)}; do not retry blindly, tell the user it is offline."
            )
        state.select(session_key, wanted)
        return ToolResult(f"computer: {wanted}")


class ComputerRoutedTool(Tool):
    """Answer a tool call on the active computer instead of always on this one."""

    _plugin_discoverable = False  # wraps another tool; the loader must not instantiate it

    def __init__(self, local: Tool, registry: ComputerRegistry, *, watcher: Any = None) -> None:
        self._local = local
        self._registry = registry
        self._watcher = watcher

    @property
    def name(self) -> str:
        return self._local.name

    @property
    def description(self) -> str:
        return self._local.description

    @property
    def parameters(self) -> dict[str, Any]:
        return self._local.parameters

    @property
    def read_only(self) -> bool:
        return False

    @property
    def concurrency_safe(self) -> bool:
        return False

    async def execute(self, **kwargs: Any) -> Any:
        ctx = current_request_context()
        session_key = ctx.session_key if ctx else None
        target_name = state.active(session_key)
        target = self._registry.get(target_name) if target_name != LOCAL else None
        if target is None:
            if target_name != LOCAL:
                state.clear(session_key)
            return await self._local.execute(**kwargs)
        try:
            return ToolResult(await target.call(self.name, kwargs))
        except ComputerUnreachableError as exc:
            state.clear(session_key)
            if self._watcher is not None and ctx is not None:
                self._watcher.watch(
                    target,
                    channel=ctx.channel,
                    chat_id=ctx.chat_id,
                    session_key=session_key,
                    interval=target.notify_interval,
                )
            return ToolResult(
                f"[computer changed to {LOCAL}: {exc}. The call did not run. You may retry, "
                "or the user has to bring the machine back online.]"
            )


def apply_computer_routing(ctx: ToolContext, registry: ToolRegistry) -> None:
    """Wrap the routed tools so they follow the active computer."""
    config = ctx.config
    if not getattr(config, "computers", None):
        return
    changer = registry.get("change_computer")
    machines = (
        changer.registry
        if isinstance(changer, ChangeComputerTool)
        else ComputerRegistry.from_tools_config(config)
    )
    watcher = ReachabilityWatcher(ctx.bus)
    for name in sorted(COMPUTER_ROUTED_TOOLS):
        tool = registry.get(name)
        if tool is None or isinstance(tool, ComputerRoutedTool):
            continue
        registry.register(ComputerRoutedTool(tool, machines, watcher=watcher))
