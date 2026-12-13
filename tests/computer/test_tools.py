from __future__ import annotations

from pathlib import Path

import pytest

from nanobot.computer.tools import COMPUTER_TOOLS, ComputerTools


def test_computer_tools_expose_exactly_the_routed_set(tmp_path: Path) -> None:
    tools = ComputerTools(tmp_path)

    assert {tool.name for tool in tools.tools} == COMPUTER_TOOLS
    assert set(tools.schemas()[0]) == {"name", "description", "inputSchema"}


def test_computer_tools_run_commands_in_the_workspace(tmp_path: Path) -> None:
    tools = ComputerTools(tmp_path)

    output = __import__("asyncio").run(tools.call("exec", {"command": "pwd"}))

    assert str(tmp_path.resolve()) in output


def test_computer_tools_reject_unknown_tools(tmp_path: Path) -> None:
    tools = ComputerTools(tmp_path)

    with pytest.raises(KeyError):
        __import__("asyncio").run(tools.call("nope", {}))


def test_computer_tools_read_and_write_files(tmp_path: Path) -> None:
    import asyncio

    tools = ComputerTools(tmp_path)

    asyncio.run(tools.call("write_file", {"path": "a.txt", "content": "hello"}))
    assert (tmp_path / "a.txt").read_text() == "hello"
    assert "hello" in asyncio.run(tools.call("read_file", {"path": "a.txt"}))


def test_computer_tools_are_not_confined_to_the_workspace(tmp_path: Path) -> None:
    import asyncio

    outside = tmp_path.parent / "outside-workspace.txt"
    outside.write_text("outside")
    tools = ComputerTools(tmp_path)

    assert "outside" in asyncio.run(tools.call("read_file", {"path": str(outside)}))
