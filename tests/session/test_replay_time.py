"""Tests for user-turn time annotations on the inference replay."""

from __future__ import annotations

from nanobot.session.manager import Session
from nanobot.session.replay_time import (
    annotate_user_message_times,
    annotate_user_turn,
    format_message_time,
    strip_message_time_prefix,
)
from nanobot.session.summary import SUMMARY_CONTINUATION_TEXT


def test_format_message_time_compacts_iso_values() -> None:
    assert format_message_time("2026-09-30T10:52:03.123456") == "2026-09-30 10:52"
    assert format_message_time("2026-09-30 10:52:03") == "2026-09-30 10:52"


def test_format_message_time_rejects_empty_and_falls_back_on_garbage() -> None:
    assert format_message_time(None) is None
    assert format_message_time("") is None
    assert format_message_time("   ") is None
    assert format_message_time("not-a-date-at-all") == "not-a-date-at-al"


def test_annotate_marks_user_turns_only() -> None:
    messages = [
        {"role": "user", "content": "привет", "timestamp": "2026-09-30T10:52:03.000000"},
        {"role": "assistant", "content": "привет!", "timestamp": "2026-09-30T10:52:05.000000"},
        {"role": "tool", "content": "ok", "tool_call_id": "c1"},
        {"role": "user", "content": "ещё раз", "timestamp": "2026-09-30T11:01:00.000000"},
    ]

    annotated = annotate_user_message_times(messages)

    assert annotated[0]["content"] == "[Message Time: 2026-09-30 10:52]\nпривет"
    assert annotated[1]["content"] == "привет!"
    assert annotated[2]["content"] == "ok"
    assert annotated[3]["content"] == "[Message Time: 2026-09-30 11:01]\nещё раз"


def test_annotate_strips_exposed_timestamps_and_does_not_mutate_input() -> None:
    messages = [{"role": "user", "content": "hi", "timestamp": "2026-09-30T10:52:03"}]

    annotated = annotate_user_message_times(messages)

    assert all("timestamp" not in message for message in annotated)
    assert messages[0] == {"role": "user", "content": "hi", "timestamp": "2026-09-30T10:52:03"}


def test_annotate_skips_non_string_content_and_is_idempotent() -> None:
    messages = [
        {"role": "user", "content": [{"type": "image_url"}], "timestamp": "2026-09-30T10:52:03"},
        {"role": "user", "content": "[Message Time: 2026-09-30 10:52]\nhi", "timestamp": "2026-09-30T10:52:03"},
        {"role": "user", "content": "no timestamp"},
    ]

    annotated = annotate_user_message_times(messages)

    assert annotated[0]["content"] == [{"type": "image_url"}]
    assert annotated[1]["content"] == "[Message Time: 2026-09-30 10:52]\nhi"
    assert annotated[2]["content"] == "no timestamp"


def test_get_history_exposes_timestamps_only_on_request() -> None:
    session = Session(key="test:expose")
    session.add_message("user", "question")
    session.add_message("assistant", "answer")

    assert all("timestamp" not in m for m in session.get_history())
    exposed = session.get_history(expose_timestamps=True)
    assert exposed[0]["timestamp"]
    assert exposed[1]["timestamp"]


def test_get_history_does_not_expose_hidden_continuation_timestamps() -> None:
    session = Session(key="test:hidden")
    session.add_message("user", "question")
    session.commit_summary_checkpoint("summary text")
    session.add_message("user", "after summarization")

    exposed = session.get_history(expose_timestamps=True)

    # The hidden continuation row is not replayed at all (its replacement is the
    # session summary), so it can never leak a time prefix into the prompt.
    assert all(m.get("content") != SUMMARY_CONTINUATION_TEXT for m in exposed)
    assert [m["content"] for m in exposed] == ["after summarization"]
    assert exposed[0]["timestamp"]


def test_strip_message_time_prefix_undoes_one_annotation() -> None:
    timestamp = "2026-09-30T10:52:03+00:00"
    annotated = annotate_user_turn("привет", timestamp, "Asia/Yekaterinburg")

    assert annotated == "[Message Time: 2026-09-30 15:52]\nпривет"
    assert strip_message_time_prefix(annotated) == "привет"
    assert strip_message_time_prefix("привет") == "привет"
    assert strip_message_time_prefix([{"type": "text", "text": "привет"}]) == [
        {"type": "text", "text": "привет"}
    ]
    # Only a leading stamp is removed; the body is never rewritten.
    assert strip_message_time_prefix("a\n[Message Time: x]\nб") == "a\n[Message Time: x]\nб"


def test_annotate_is_idempotent_and_survives_a_strip_round_trip() -> None:
    timestamp = "2026-09-30T10:52:03+00:00"

    once = annotate_user_turn("привет", timestamp, "Asia/Yekaterinburg")
    twice = annotate_user_turn(once, timestamp, "Asia/Yekaterinburg")
    replayed = annotate_user_message_times(
        [{"role": "user", "content": strip_message_time_prefix(twice), "timestamp": timestamp}],
        "Asia/Yekaterinburg",
    )[0]["content"]

    assert twice == once
    assert replayed == once
