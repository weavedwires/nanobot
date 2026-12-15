import json
from pathlib import Path
from unittest.mock import AsyncMock, MagicMock

import pytest

from nanobot.agent.loop import AgentLoop
from nanobot.agent.tools.context import RequestContext, request_context
from nanobot.agent.tools.cron import CronTool
from nanobot.agent.tools.registry import ToolRegistry
from nanobot.bus.events import InboundMessage
from nanobot.bus.queue import MessageBus
from nanobot.cron.bound_runner import run_bound_cron_job
from nanobot.cron.service import CronService
from nanobot.cron.session_turns import CRON_TRIGGER_META
from nanobot.cron.types import CronSchedule
from nanobot.providers.base import LLMResponse


def _registry(service: CronService) -> ToolRegistry:
    tools = ToolRegistry()
    tools.register(CronTool(service, default_timezone="UTC"))
    return tools


def _make_loop(tmp_path: Path) -> AgentLoop:
    bus = MessageBus()
    provider = MagicMock(aclose=AsyncMock())
    provider.get_default_model.return_value = "test-model"
    provider.estimate_prompt_tokens.return_value = (10_000, "test")
    provider.generation.max_tokens = 4096
    provider.chat_stream_with_retry = AsyncMock(
        return_value=LLMResponse(content="ok", tool_calls=[]),
    )
    loop = AgentLoop(
        bus=bus,
        provider=provider,
        workspace=tmp_path,
        model="test-model",
        context_window_tokens=128_000,
    )
    loop.tools.get_definitions = MagicMock(return_value=[])
    return loop


def _cron_message(*, before_run: str, journal: bool, key: str = "telegram:chat") -> InboundMessage:
    return InboundMessage(
        channel="telegram",
        sender_id="cron",
        chat_id="chat",
        content="Check the weather",
        metadata={
            CRON_TRIGGER_META: {
                "job_id": "job1",
                "job_name": "Weather",
                "run_id": "run1",
                "prompt_ref": {"id": "cron.agent_turn.reminder", "version": 1, "sha256": "x"},
                "before_run": before_run,
                "journal": journal,
                "persist_content": "Scheduled cron job triggered: Weather\n\nCheck the weather",
            },
        },
        session_key_override=key,
    )


async def test_tool_add_and_update_persist_before_run_and_journal(tmp_path: Path):
    service = CronService(tmp_path / "jobs.json")
    await service.start()
    try:
        tools = _registry(service)
        with request_context(RequestContext("telegram", "chat", session_key="telegram:chat")):
            result = await tools.execute("cron", {
                "action": "add",
                "message": "Check the weather",
                "every_seconds": 3600,
                "before_run": "new",
                "journal": False,
            })
        assert "Created job" in result
        job = service.list_jobs()[0]
        assert job.payload.before_run == "new"
        assert job.payload.journal is False

        stored = json.loads((tmp_path / "jobs.json").read_text(encoding="utf-8"))
        payload = stored["jobs"][0]["payload"]
        assert payload["beforeRun"] == "new"
        assert payload["journal"] is False

        reloaded = CronService(tmp_path / "jobs.json")
        await reloaded.start()
        try:
            loaded_job = reloaded.list_jobs()[0]
            assert loaded_job.payload.before_run == "new"
            assert loaded_job.payload.journal is False
        finally:
            reloaded.stop()

        result = await tools.execute("cron", {
            "action": "update",
            "job_id": job.id,
            "before_run": "compact",
            "journal": True,
        })
        assert "Updated" in result
        updated = service.get_job(job.id)
        assert updated is not None
        assert updated.payload.before_run == "compact"
        assert updated.payload.journal is True

        result = await tools.execute("cron", {
            "action": "update",
            "job_id": job.id,
            "message": "Check the weather again",
        })
        assert "Updated" in result
        preserved = service.get_job(job.id)
        assert preserved is not None
        assert preserved.payload.before_run == "compact"
        assert preserved.payload.journal is True

        listed = await tools.execute("cron", {"action": "list"})
        assert "Before run: compact (journal: yes)" in listed
    finally:
        service.stop()


async def test_tool_rejects_unknown_before_run(tmp_path: Path):
    service = CronService(tmp_path / "jobs.json")
    with request_context(RequestContext("telegram", "chat", session_key="telegram:chat")):
        result = await _registry(service).execute("cron", {
            "action": "add",
            "message": "Check the weather",
            "every_seconds": 3600,
            "before_run": "clear",
        })
    assert "before_run" in result and "not one of" in result


async def test_bound_runner_forwards_before_run_and_journal(tmp_path: Path):
    cron = CronService(tmp_path / "jobs.json")
    job = cron.add_job(
        "Weather",
        CronSchedule(kind="every", every_ms=3_600_000),
        "Check the weather",
        session_key="telegram:chat",
        origin_channel="telegram",
        origin_chat_id="chat",
        before_run="compact",
        journal=False,
    )
    agent = MagicMock(submit_cron_turn=AsyncMock(return_value=None))

    await run_bound_cron_job(job, agent=agent, cron=cron)

    message = agent.submit_cron_turn.await_args.args[0]
    trigger = message.metadata[CRON_TRIGGER_META]
    assert trigger["before_run"] == "compact"
    assert trigger["journal"] is False


async def test_cron_new_without_journal_drops_session_history(tmp_path: Path):
    loop = _make_loop(tmp_path)
    key = "telegram:chat"
    session = await loop.sessions.state.get(key)
    session.add_message("user", "old user message")
    session.add_message("assistant", "old assistant reply")
    await loop.sessions.state.finish_turn(session)
    loop.consolidator.archive_session = AsyncMock(return_value="Summary.")

    await loop._process_message(_cron_message(before_run="new", journal=False, key=key))

    loop.consolidator.archive_session.assert_not_awaited()
    current = await loop.sessions.state.get(key)
    contents = [message.get("content") for message in current.messages]
    assert "old user message" not in contents
    assert "old assistant reply" not in contents
    assert any("Check the weather" in str(content) for content in contents)
    await loop.aclose()


async def test_cron_new_with_journal_archives_old_session(tmp_path: Path):
    loop = _make_loop(tmp_path)
    key = "telegram:chat"
    session = await loop.sessions.state.get(key)
    session.add_message("user", "old user message")
    session.add_message("assistant", "old assistant reply")
    await loop.sessions.state.finish_turn(session)
    loop.consolidator.archive_session = AsyncMock(return_value="Summary.")

    await loop._process_message(_cron_message(before_run="new", journal=True, key=key))

    loop.consolidator.archive_session.assert_awaited_once()
    call = loop.consolidator.archive_session.await_args
    assert call.kwargs["persist"] is True
    assert call.args[0].messages[0]["content"] == "old user message"
    current = await loop.sessions.state.get(key)
    contents = [message.get("content") for message in current.messages]
    assert "old user message" not in contents
    await loop.aclose()


@pytest.mark.parametrize("journal", [True, False])
async def test_cron_compact_passes_journal_to_consolidator(tmp_path: Path, journal: bool):
    loop = _make_loop(tmp_path)
    key = "telegram:chat"
    session = await loop.sessions.state.get(key)
    session.add_message("user", "old user message")
    await loop.sessions.state.finish_turn(session)
    loop.consolidator.compact_idle_session = AsyncMock(return_value="Summary.")

    await loop._process_message(_cron_message(before_run="compact", journal=journal, key=key))

    loop.consolidator.compact_idle_session.assert_awaited_once()
    assert loop.consolidator.compact_idle_session.await_args.kwargs["persist"] is journal
    await loop.aclose()
