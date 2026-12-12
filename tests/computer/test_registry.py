from __future__ import annotations

import asyncio
from pathlib import Path

import pytest

from nanobot.computer.client import ComputerUnreachable
from nanobot.computer.registry import ComputerRegistry
from nanobot.computer.state import LOCAL
from nanobot.config.schema import ToolsConfig


def _registry() -> ComputerRegistry:
    return ComputerRegistry.from_tools_config(
        ToolsConfig.model_validate(
            {
                "computers": {
                    "box": {"connection": {"type": "http", "url": "http://box:8380", "token": "t"}},
                    "laptop": {"connection": {"type": "ssh", "mode": "connect", "host": "lap", "user": "u"}},
                }
            }
        )
    )


def test_registry_lists_local_first_then_names() -> None:
    registry = _registry()

    assert registry.names() == [LOCAL, "box", "laptop"]
    assert registry.is_remote("box") is True
    assert registry.is_remote(LOCAL) is False
    assert registry.is_remote("nope") is False
    assert bool(registry) is True


def test_registry_is_empty_without_configuration() -> None:
    registry = ComputerRegistry.from_tools_config(ToolsConfig())

    assert bool(registry) is False
    assert registry.names() == [LOCAL]
    assert registry.get("box") is None


def test_registry_builds_targets_with_the_connection_from_config() -> None:
    target = _registry().get("box")

    assert target is not None
    assert target.base_url == "http://box:8380"
    assert target.token == "t"


def test_require_reachable_rejects_unknown_machines() -> None:
    registry = _registry()

    with pytest.raises(ComputerUnreachable, match="unknown computer"):
        asyncio.run(registry.require_reachable("ghost"))


def test_require_reachable_asks_the_target(monkeypatch) -> None:
    registry = _registry()
    target = registry.get("box")
    assert target is not None
    checked: list[bool] = []

    async def fake_check() -> None:
        checked.append(True)

    monkeypatch.setattr(target, "check", fake_check)
    monkeypatch.setattr(registry, "_targets", {"box": target})

    asyncio.run(registry.require_reachable("box"))

    assert checked == [True]
