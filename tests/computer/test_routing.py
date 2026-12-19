from __future__ import annotations

import asyncio
from pathlib import Path
from typing import Any

from nanobot.agent.tools.base import Tool, ToolResult
from nanobot.agent.tools.computers import ComputerRoutedTool
from nanobot.agent.tools.context import RequestContext, request_context
from nanobot.computer import state
from nanobot.computer.client import ComputerUnreachableError
from nanobot.computer.registry import ComputerRegistry


class _LocalTool(Tool):
    name = "exec"

    @property
    def description(self) -> str:
        return "local exec"

    @property
    def parameters(self) -> dict[str, Any]:
        return {"type": "object", "properties": {"command": {"type": "string"}}}

    async def execute(self, **kwargs: Any) -> Any:
        return ToolResult(f"local:{kwargs.get('command')}")


class _Remote:
    def __init__(self, name: str) -> None:
        self.name = name
        self.calls: list[tuple[str, dict[str, Any]]] = []

    async def call(self, tool: str, arguments: dict[str, Any]) -> str:
        self.calls.append((tool, arguments))
        return f"remote:{arguments.get('command')}"


class _DeadRemote:
    name = "box"

    async def call(self, tool: str, arguments: dict[str, Any]) -> str:
        raise ComputerUnreachableError("box: ConnectionRefusedError")


class _Registry(ComputerRegistry):
    def __init__(self, targets: dict[str, Any]) -> None:
        self._targets = targets

    def get(self, name: str) -> Any:
        return self._targets.get(name)


def _run(coro):
    return asyncio.run(coro)


def _ctx(session_key: str = "s1"):
    return request_context(
        RequestContext(channel="test", chat_id="1", session_key=session_key, workspace=Path("."))
    )


def test_local_call_uses_the_local_tool() -> None:
    tool = ComputerRoutedTool(_LocalTool(), _Registry({}))
    with _ctx():
        assert _run(tool.execute(command="pwd")) == "local:pwd"


def test_remote_call_goes_to_the_active_computer() -> None:
    remote = _Remote("box")
    tool = ComputerRoutedTool(_LocalTool(), _Registry({"box": remote}))
    with _ctx():
        state.select("s1", "box")
        try:
            assert _run(tool.execute(command="pwd")) == "remote:pwd"
            assert remote.calls == [("exec", {"command": "pwd"})]
        finally:
            state.clear("s1")


def test_dead_remote_reports_and_falls_back_to_local() -> None:
    tool = ComputerRoutedTool(_LocalTool(), _Registry({"box": _DeadRemote()}))
    with _ctx("s2"):
        state.select("s2", "box")
        try:
            result = _run(tool.execute(command="pwd"))
            assert "computer changed to local" in result
            assert state.active("s2") == "local"
            assert _run(tool.execute(command="pwd")) == "local:pwd"
        finally:
            state.clear("s2")


def test_state_is_per_session() -> None:
    state.select("a", "box")
    try:
        assert state.active("a") == "box"
        assert state.active("b") == "local"
    finally:
        state.clear("a")


class _FakeRegistry:
    def __init__(self, reachable: bool) -> None:
        self._reachable = reachable

    def names(self) -> list[str]:
        return ["local", "box"]

    async def require_reachable(self, name: str):
        if not self._reachable:
            raise ComputerUnreachableError("box: ConnectionRefusedError")
        return _Remote(name)

    def get(self, name):
        return None


def _change(reachable: bool):
    from nanobot.agent.tools.computers import ChangeComputerTool

    return ChangeComputerTool(_FakeRegistry(reachable))


def test_change_computer_reports_the_current_machine() -> None:
    tool = _change(True)
    with _ctx("s3"):
        assert "local" in _run(tool.execute())


def test_change_computer_switches_to_a_reachable_machine() -> None:
    tool = _change(True)
    with _ctx("s3"):
        try:
            assert _run(tool.execute(computer="box")) == "computer: box"
            assert state.active("s3") == "box"
            assert _run(tool.execute(computer="local")) == "computer: local"
            assert state.active("s3") == "local"
        finally:
            state.clear("s3")


def test_change_computer_refuses_an_offline_machine_and_keeps_local() -> None:
    tool = _change(False)
    with _ctx("s4"):
        try:
            result = _run(tool.execute(computer="box"))
            assert "cannot switch to box" in result
            assert "do not retry" in result
            assert state.active("s4") == "local"
        finally:
            state.clear("s4")


def test_change_computer_is_only_enabled_when_machines_are_configured() -> None:
    from nanobot.agent.tools.computers import ChangeComputerTool
    from nanobot.agent.tools.context import ToolContext
    from nanobot.config.schema import ToolsConfig

    without = ToolContext(config=ToolsConfig(), workspace=".")
    with_machine = ToolContext(
        config=ToolsConfig.model_validate({"computers": {"box": {"connection": {"type": "http"}}}}),
        workspace=".",
    )

    assert ChangeComputerTool.enabled(without) is False
    assert ChangeComputerTool.enabled(with_machine) is True


def test_routing_shares_the_change_computer_registry() -> None:
    from nanobot.agent.tools.computers import ChangeComputerTool, ComputerRoutedTool, apply_computer_routing
    from nanobot.agent.tools.context import ToolContext
    from nanobot.agent.tools.registry import ToolRegistry
    from nanobot.config.schema import ToolsConfig

    ctx = ToolContext(
        config=ToolsConfig.model_validate(
            {"computers": {"box": {"connection": {"type": "http", "url": "http://x:1"}}}}
        ),
        workspace=".",
    )
    changer = ChangeComputerTool(_Registry({"box": _Remote("box")}))
    registry = ToolRegistry()
    registry.register(changer)
    registry.register(_LocalTool())

    apply_computer_routing(ctx, registry)

    routed = registry.get("exec")
    assert isinstance(routed, ComputerRoutedTool)
    assert routed._registry is changer.registry  # noqa: SLF001
    assert registry.get("put") is not None
    assert registry.get("get") is not None


def test_routing_wraps_every_routed_tool_once() -> None:
    from nanobot.agent.tools.computers import ComputerRoutedTool, apply_computer_routing
    from nanobot.agent.tools.context import ToolContext
    from nanobot.agent.tools.registry import ToolRegistry
    from nanobot.config.schema import ToolsConfig

    ctx = ToolContext(
        config=ToolsConfig.model_validate(
            {"computers": {"box": {"connection": {"type": "http", "url": "http://x:1"}}}}
        ),
        workspace=".",
    )
    registry = ToolRegistry()
    registry.register(_LocalTool())
    registry.register(_LocalTool2())

    apply_computer_routing(ctx, registry)
    apply_computer_routing(ctx, registry)

    assert isinstance(registry.get("exec"), ComputerRoutedTool)
    assert isinstance(registry.get("read_file"), ComputerRoutedTool)


def test_routing_leaves_tools_alone_without_machines() -> None:
    from nanobot.agent.tools.computers import apply_computer_routing
    from nanobot.agent.tools.context import ToolContext
    from nanobot.agent.tools.registry import ToolRegistry
    from nanobot.config.schema import ToolsConfig

    ctx = ToolContext(config=ToolsConfig(), workspace=".")
    registry = ToolRegistry()
    registry.register(_LocalTool())

    apply_computer_routing(ctx, registry)

    assert isinstance(registry.get("exec"), _LocalTool)


class _LocalTool2(_LocalTool):
    name = "read_file"
