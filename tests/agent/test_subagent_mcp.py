from pathlib import Path
from unittest.mock import MagicMock

import pytest

from nanobot.agent.memory import Consolidator
from nanobot.agent.subagent import SubagentManager, _ad_hoc_server_config
from nanobot.agent.tools.base import Tool, ToolResult
from nanobot.agent.tools.mcp import MCPProvider
from nanobot.agent.tools.registry import ToolRegistry
from nanobot.agent.tools.subagent import SubagentTool
from nanobot.bus.queue import MessageBus
from nanobot.config.schema import MCPServerConfig


class _FakeTool(Tool):
    def __init__(self, name: str) -> None:
        self._name = name

    @property
    def name(self) -> str:
        return self._name

    @property
    def description(self) -> str:
        return self._name

    @property
    def parameters(self) -> dict:
        return {"type": "object", "properties": {}}

    async def execute(self, **kwargs) -> str:
        return ToolResult.ok("ok")


def _manager() -> SubagentManager:
    return SubagentManager(
        workspace=Path("/tmp"),
        bus=MessageBus(),
        max_tool_result_chars=16_000,
        consolidator=MagicMock(spec=Consolidator),
    )


def test_tools_for_servers_groups_by_server_and_skips_unknown():
    registry = ToolRegistry()
    registry.register(_FakeTool("mcp_playwright_browser_navigate"))
    registry.register(_FakeTool("mcp_playwright_browser_click"))
    registry.register(_FakeTool("mcp_walletbot_balance_get"))
    registry.register(_FakeTool("read_file"))
    provider = MCPProvider(
        {
            "playwright": MCPServerConfig(command="npx"),
            "walletbot": MCPServerConfig(url="https://example.test/mcp"),
        },
        registry,
    )

    grouped = provider.tools_for_servers(["playwright", "walletbot", "datalachat"])

    assert set(grouped) == {"playwright", "walletbot"}
    assert [tool.name for tool in grouped["playwright"]] == [
        "mcp_playwright_browser_navigate",
        "mcp_playwright_browser_click",
    ]
    assert [tool.name for tool in grouped["walletbot"]] == ["mcp_walletbot_balance_get"]
    assert provider.server_config("playwright") is provider._servers["playwright"]
    assert provider.server_config("missing") is None


def test_tools_for_servers_empty_when_nothing_granted():
    provider = MCPProvider({"playwright": MCPServerConfig(command="npx")}, ToolRegistry())
    assert provider.tools_for_servers([]) == {}
    assert provider.tools_for_servers(["playwright"]) == {"playwright": []}


def test_ad_hoc_server_config_accepts_stdio_and_http():
    stdio = _ad_hoc_server_config(
        "fetcher", {"name": "fetcher", "command": "npx", "args": ["-y", "pkg"], "tool_timeout": 45}
    )
    assert stdio.command == "npx"
    assert stdio.args == ["-y", "pkg"]
    assert stdio.tool_timeout == 45

    http = _ad_hoc_server_config("remote", {"name": "remote", "url": "https://example.test/mcp"})
    assert http.url == "https://example.test/mcp"


@pytest.mark.parametrize(
    "payload, message",
    [
        ({"command": "npx"}, "requires a non-empty name"),
        ({"name": "x"}, "requires command or url"),
        ({"name": "x", "command": "npx", "bogus": 1}, "unknown keys: bogus"),
    ],
)
def test_ad_hoc_server_config_rejects_bad_payloads(payload, message):
    with pytest.raises(ValueError, match=message):
        _ad_hoc_server_config(str(payload.get("name") or ""), payload)


def test_subagent_manager_without_provider_reports_shared_unavailable():
    manager = _manager()
    assert manager.mcp_provider is None


def test_subagent_tool_exposes_mcp_parameters():
    schema = SubagentTool.parameters.fget(MagicMock())  # type: ignore[attr-defined]
    properties = schema["properties"]
    assert {"mcp", "mcp_fresh", "mcp_new"} <= set(properties)
    assert properties["mcp"]["type"] == "array"
    assert properties["mcp_new"]["items"]["type"] == "object"
    assert "mcp" not in schema.get("required", [])
