from __future__ import annotations

from pathlib import Path
from typing import Any

from nanobot.agent.context import ContextBuilder
from nanobot.agent.tools.base import Tool
from nanobot.agent.tools.registry import ToolRegistry
from nanobot.agent.tools.tool_search import (
    DEFERRED_TOOLS_METADATA_KEY,
    TOOL_SEARCH_NAME,
    DeferredToolSet,
    ToolSearchTool,
    active_names_from_metadata,
    record_active_names,
)
from nanobot.config.schema import MCPServerConfig, ToolsConfig


class _FakeTool(Tool):
    def __init__(self, name: str, description: str) -> None:
        self._name = name
        self._description = description

    @property
    def name(self) -> str:
        return self._name

    @property
    def description(self) -> str:
        return self._description

    @property
    def parameters(self) -> dict[str, Any]:
        return {"type": "object", "properties": {}}

    async def execute(self, **kwargs: Any) -> str:
        return "ok"


def _nextcloud_tools() -> list[_FakeTool]:
    return [
        _FakeTool("mcp_nextcloud_read_file", "Read a file from Nextcloud Files."),
        _FakeTool("mcp_nextcloud_upload_file", "Upload or create a new file in Nextcloud."),
        _FakeTool("mcp_nextcloud_list_decks", "List kanban boards in Deck."),
    ]


def _n8n_tools() -> list[_FakeTool]:
    return [
        _FakeTool("mcp_n8n_create_workflow", "Create an n8n workflow with nodes and connections."),
        _FakeTool("mcp_n8n_list_executions", "List recent n8n workflow executions."),
        _FakeTool("mcp_n8n_create_telegram_bot", "Wire a Telegram bot trigger into n8n."),
    ]


def _filled_registry() -> tuple[ToolRegistry, DeferredToolSet]:
    registry = ToolRegistry()
    deferred = registry.attach_deferred(None)
    for tool in _nextcloud_tools():
        registry.add_deferred(
            tool,
            server="nextcloud",
            server_description="Files, Deck boards and Talk on the personal Nextcloud.",
        )
    for tool in _n8n_tools():
        registry.add_deferred(
            tool,
            server="n8n",
            server_description="Workflows, executions and Telegram bots in the n8n instance.",
        )
    return registry, deferred


def test_catalog_lists_servers_with_descriptions_and_tool_counts() -> None:
    _, deferred = _filled_registry()

    catalog = deferred.catalog()

    assert "**nextcloud** (3 tools) — Files, Deck boards and Talk" in catalog
    assert "**n8n** (3 tools) — Workflows, executions" in catalog


def test_catalog_falls_back_to_short_tool_names() -> None:
    registry = ToolRegistry()
    registry.add_deferred(_FakeTool("mcp_email_list_emails", "List emails."), server="email")

    catalog = registry.catalog_text()

    assert "**email** (1 tools): list_emails" in catalog
    assert "mcp_email_" not in catalog


def test_search_ranks_the_matching_server_first() -> None:
    _, deferred = _filled_registry()

    files = deferred.search("upload a file to Nextcloud")
    bots = deferred.search("создать Telegram бота в n8n")

    assert files and files[0].name.startswith("mcp_nextcloud_")
    assert bots and bots[0].name == "mcp_n8n_create_telegram_bot"


def test_search_respects_limit_and_unknown_queries() -> None:
    _, deferred = _filled_registry()

    assert len(deferred.search("file", limit=1)) == 1
    assert deferred.search("zzz-nothing-matches") == []


def test_deferred_tools_stay_out_of_definitions_until_search_runs() -> None:
    registry, _ = _filled_registry()
    registered = {schema["function"]["name"] for schema in registry.get_definitions()}

    assert TOOL_SEARCH_NAME in registered
    assert not any(name.startswith("mcp_") for name in registered)
    assert registry.get("mcp_nextcloud_read_file") is None


def test_tool_search_is_registered_once() -> None:
    registry, _ = _filled_registry()

    names = [schema["function"]["name"] for schema in registry.get_definitions()]

    assert names.count(TOOL_SEARCH_NAME) == 1


async def test_tool_search_activates_tools_for_the_next_request() -> None:
    registry, deferred = _filled_registry()
    search = registry.get(TOOL_SEARCH_NAME)
    assert isinstance(search, ToolSearchTool)

    result = await search.execute(query="upload file to nextcloud", limit=2)

    assert "mcp_nextcloud_upload_file" in result
    active = {schema["function"]["name"] for schema in registry.get_definitions()}
    assert "mcp_nextcloud_upload_file" in active
    assert "mcp_nextcloud_upload_file" in registry.active_deferred_names
    assert registry.get("mcp_nextcloud_upload_file") is not None


async def test_tool_search_reports_servers_when_nothing_matches() -> None:
    registry, _ = _filled_registry()
    search = registry.get(TOOL_SEARCH_NAME)
    assert isinstance(search, ToolSearchTool)

    result = await search.execute(query="quantum flux capacitor")

    assert "No deferred tool matched" in result
    assert "n8n, nextcloud" in result


def test_removing_a_server_drops_its_deferred_tools() -> None:
    registry, deferred = _filled_registry()

    removed = registry.remove_deferred_server("n8n")

    assert removed == 3
    assert deferred.names() == sorted(tool.name for tool in _nextcloud_tools())


def test_restricted_registry_shares_deferred_tools(tmp_path: Path) -> None:
    registry, _ = _filled_registry()
    registry.activate_deferred(["mcp_nextcloud_read_file"])
    restricted = ToolRegistry()
    for name in registry.tool_names:
        tool = registry.get(name)
        assert tool is not None
        restricted.register(tool)
    restricted.adopt_deferred_state(registry)

    active = {schema["function"]["name"] for schema in restricted.get_definitions()}
    assert "mcp_nextcloud_read_file" in active
    assert restricted.get("mcp_nextcloud_read_file") is not None

    restricted.activate_deferred(["mcp_n8n_create_telegram_bot"])
    assert "mcp_n8n_create_telegram_bot" in restricted.active_deferred_names
    assert "mcp_n8n_create_telegram_bot" not in registry.active_deferred_names


def test_loaded_tools_are_per_session_view() -> None:
    registry, _ = _filled_registry()
    chat_a = registry.deferred_view(active=["mcp_nextcloud_read_file"])
    chat_b = registry.deferred_view()

    names_a = {schema["function"]["name"] for schema in chat_a.get_definitions()}
    names_b = {schema["function"]["name"] for schema in chat_b.get_definitions()}

    assert "mcp_nextcloud_read_file" in names_a
    assert not any(name.startswith("mcp_") for name in names_b)
    assert chat_a.get("mcp_nextcloud_read_file") is not None
    assert chat_b.get("mcp_nextcloud_read_file") is None
    assert registry.active_deferred_names == []


async def test_search_in_one_chat_does_not_load_tools_for_another() -> None:
    registry, _ = _filled_registry()
    seen: list[list[str]] = []
    chat_a = registry.deferred_view(on_activate=lambda names: seen.append(names))
    chat_b = registry.deferred_view()
    search = chat_a.get(TOOL_SEARCH_NAME)
    assert isinstance(search, ToolSearchTool)

    await search.execute(query="upload file to nextcloud", limit=1)

    assert chat_a.active_deferred_names == ["mcp_nextcloud_upload_file"]
    assert chat_b.active_deferred_names == []
    assert seen == [["mcp_nextcloud_upload_file"]]


def test_loaded_set_round_trips_through_session_metadata() -> None:
    metadata: dict[str, Any] = {}
    assert record_active_names(metadata, ["mcp_n8n_list_executions", "mcp_nextcloud_read_file"])
    assert not record_active_names(metadata, ["mcp_nextcloud_read_file", "mcp_n8n_list_executions"])

    expected = ["mcp_n8n_list_executions", "mcp_nextcloud_read_file"]
    assert active_names_from_metadata(metadata) == expected
    assert metadata[DEFERRED_TOOLS_METADATA_KEY] == expected
    assert active_names_from_metadata({}) == []
    assert active_names_from_metadata({DEFERRED_TOOLS_METADATA_KEY: "junk"}) == []


def test_restoring_a_session_after_restart_brings_back_its_tools() -> None:
    registry, _ = _filled_registry()
    metadata = {DEFERRED_TOOLS_METADATA_KEY: ["mcp_nextcloud_upload_file", "gone_tool"]}

    restored = registry.deferred_view(active=active_names_from_metadata(metadata))

    names = {schema["function"]["name"] for schema in restored.get_definitions()}
    assert "mcp_nextcloud_upload_file" in names
    assert restored.active_deferred_names == ["mcp_nextcloud_upload_file"]


def test_system_prompt_includes_catalog_only_when_configured(tmp_path: Path) -> None:
    workspace = tmp_path / "workspace"
    workspace.mkdir()

    without = ContextBuilder(workspace).build_system_prompt()
    with_catalog = ContextBuilder(
        workspace, tool_catalog=lambda: "- **nextcloud** (3 tools) — Files and Deck.",
    ).build_system_prompt()

    assert "MCP tool catalog" not in without
    assert "MCP tool catalog" in with_catalog
    assert "**nextcloud** (3 tools)" in with_catalog


def test_loop_hook_persists_loaded_tools_in_session_metadata() -> None:
    from nanobot.agent.loop import AgentLoop
    from nanobot.session.manager import Session

    session = Session(key="websocket:chat-1")
    AgentLoop._remember_active_deferred_tools(session, ["mcp_nextcloud_read_file"])

    assert active_names_from_metadata(session.metadata) == ["mcp_nextcloud_read_file"]


def test_config_exposes_lazy_flag_and_server_description() -> None:
    config = ToolsConfig.model_validate(
        {"mcpLazyTools": True, "mcpServers": {"n8n": {"url": "http://x", "description": "Bots."}}}
    )

    assert config.mcp_lazy_tools is True
    server: MCPServerConfig = config.mcp_servers["n8n"]
    assert server.description == "Bots."


def test_provider_turns_on_deferred_registration_from_config() -> None:
    from nanobot.agent.tools.mcp import MCPProvider
    from nanobot.config.schema import Config

    registry = ToolRegistry()
    MCPProvider.from_config(Config(), registry)
    assert registry.defer_new_tools is False

    lazy_registry = ToolRegistry()
    lazy_config = Config.model_validate({"tools": {"mcpLazyTools": True}})
    MCPProvider.from_config(lazy_config, lazy_registry)
    assert lazy_registry.defer_new_tools is True
