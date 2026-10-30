"""Cron schedules without an explicit tz follow the configured agent timezone."""

from __future__ import annotations

import time
from datetime import datetime, timedelta
from zoneinfo import ZoneInfo

from nanobot.cron.service import CronService
from nanobot.cron.types import CronSchedule


def _bound_chat(chat_id: str = "chat-1") -> dict[str, str]:
    return {
        "session_key": f"websocket:{chat_id}",
        "origin_channel": "websocket",
        "origin_chat_id": chat_id,
    }


def test_tz_less_cron_uses_service_timezone_not_host_zone(tmp_path) -> None:
    """A job created without ``tz`` must fire on the configured zone's wall clock.

    ``Pacific/Kiritimati`` is UTC+14 and ``Pacific/Midway`` UTC-11, so their local
    dates are always different: picking the wrong zone moves the next run by a
    whole day and the assertion below cannot pass by luck.
    """
    service = CronService(
        tmp_path / "cron" / "jobs.json",
        default_timezone="Pacific/Kiritimati",
    )

    job = service.add_job(
        name="midnight run",
        schedule=CronSchedule(kind="cron", expr="0 0 * * *", tz=None),
        message="hello",
        **_bound_chat(),
    )

    assert job.state.next_run_at_ms is not None
    next_run = datetime.fromtimestamp(
        job.state.next_run_at_ms / 1000, tz=ZoneInfo("Pacific/Kiritimati")
    )
    assert (next_run.hour, next_run.minute) == (0, 0)
    assert next_run > datetime.now(ZoneInfo("Pacific/Kiritimati")).replace(
        second=0, microsecond=0
    )
    # The same instant in the fallback host zone is a different wall clock.
    host_view = datetime.fromtimestamp(
        job.state.next_run_at_ms / 1000, tz=datetime.now().astimezone().tzinfo
    )
    assert (host_view.hour, host_view.minute) != (0, 0) or host_view.utcoffset() == next_run.utcoffset()


def test_unknown_service_timezone_falls_back_to_host_zone(tmp_path) -> None:
    service = CronService(
        tmp_path / "cron" / "jobs.json",
        default_timezone="Not/AZone",
    )

    before = int(time.time() * 1000)
    job = service.add_job(
        name="daily",
        schedule=CronSchedule(kind="cron", expr="0 0 * * *", tz=None),
        message="hello",
        **_bound_chat(),
    )

    assert job.state.next_run_at_ms is not None
    # Fires within the next day, i.e. the schedule is still usable.
    assert before < job.state.next_run_at_ms <= before + int(timedelta(days=1).total_seconds() * 1000)


def test_explicit_job_timezone_still_wins(tmp_path) -> None:
    service = CronService(
        tmp_path / "cron" / "jobs.json",
        default_timezone="Pacific/Kiritimati",
    )

    job = service.add_job(
        name="explicit",
        schedule=CronSchedule(kind="cron", expr="0 0 * * *", tz="Pacific/Midway"),
        message="hello",
        **_bound_chat(),
    )

    assert job.state.next_run_at_ms is not None
    next_run = datetime.fromtimestamp(
        job.state.next_run_at_ms / 1000, tz=ZoneInfo("Pacific/Midway")
    )
    assert (next_run.hour, next_run.minute) == (0, 0)
