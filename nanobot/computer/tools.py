"""Build the same tool objects the agent uses, for the computer side.

The computer side must behave exactly like the agent's own file and shell tools, so it
builds them from the agent's registry instead of reimplementing anything.
"""

from __future__ import annotations

from pathlib import Path
from typing import Any

from nanobot.agent.tools.apply_patch import ApplyPatchTool
from nanobot.agent.tools.base import Tool
from nanobot.agent.tools.context import RequestContext, ToolContext, request_context
from nanobot.agent.tools.filesystem import (
    EditFileTool,
    ListDirTool,
    ReadFileTool,
    WriteFileTool,
)
from nanobot.agent.tools.loader import ToolLoader
from nanobot.agent.tools.registry import ToolRegistry
from nanobot.agent.tools.search import FindFilesTool, GrepTool
from nanobot.agent.tools.shell import ExecTool
from nanobot.config.schema import ToolsConfig

# Only these classes are loaded: the computer side must not drag in the agent's
# web, cron, subagent or image tooling (and their dependencies).
TOOL_CLASSES: tuple[type[Tool], ...] = (
    ExecTool,
    ReadFileTool,
    WriteFileTool,
    EditFileTool,
    ApplyPatchTool,
    ListDirTool,
    GrepTool,
    FindFilesTool,
)

COMPUTER_TOOLS: frozenset[str] = frozenset(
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


class ComputerTools:
    """The agent's own file and shell tools, run on behalf of the computer's user."""

    def __init__(self, workspace: Path) -> None:
        self._workspace = Path(workspace).expanduser().resolve()
        config = ToolsConfig()
        config.file.enable = True
        config.exec.enable = True
        self._ctx = ToolContext(config=config, workspace=str(self._workspace), timezone="UTC")
        self._registry = ToolRegistry()
        ToolLoader(test_classes=list(TOOL_CLASSES)).load(self._ctx, self._registry)
        for name in list(self._registry.tool_names):
            if name not in COMPUTER_TOOLS:
                self._registry.unregister(name)
        missing = sorted(COMPUTER_TOOLS - set(self._registry.tool_names))
        if missing:
            raise RuntimeError(f"computer computer side is missing built-in tools: {', '.join(missing)}")

    @property
    def workspace(self) -> Path:
        return self._workspace

    @property
    def tools(self) -> list[Tool]:
        return [tool for name in sorted(COMPUTER_TOOLS) if (tool := self._registry.get(name))]

    def schemas(self) -> list[dict[str, Any]]:
        return [
            {"name": tool.name, "description": tool.description, "inputSchema": tool.parameters}
            for tool in self.tools
        ]

    async def call(self, name: str, arguments: dict[str, Any]) -> str:
        tool = self._registry.get(name)
        if tool is None:
            raise KeyError(f"unknown tool: {name}")
        ctx = RequestContext(
            channel="computer",
            chat_id="computer",
            session_key="computer",
            workspace=self._workspace,
        )
        with request_context(ctx):
            result = await self._registry.execute(name, arguments)
        return str(result)
