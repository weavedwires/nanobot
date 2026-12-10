"""Native audio: voice notes attached to the chat request, never as files."""

from __future__ import annotations

import base64
from contextlib import contextmanager
from pathlib import Path
from types import SimpleNamespace
from typing import Iterator
from unittest.mock import AsyncMock, MagicMock, patch

import pytest

from nanobot.agent.context import ContextBuilder, TranscriptInput
from nanobot.audio import native as native_audio
from nanobot.audio.transcription import resolve_transcription_config
from nanobot.audio.transcription_registry import get_transcription_provider
from nanobot.bus.queue import MessageBus
from nanobot.config.schema import Config
from nanobot.providers.base import LLMProvider, LLMResponse
from nanobot.utils.document import split_media_attachments

_OGG = b"OggS\x00\x02\x00\x00" + b"\x00" * 40
_WAV = b"RIFF\x24\x00\x00\x00WAVEfmt " + b"\x00" * 32


def _voice(tmp_path: Path, name: str = "voice.ogg", payload: bytes = _OGG) -> Path:
    path = tmp_path / name
    path.write_bytes(payload)
    return path


def _loop(tmp_path: Path):
    from nanobot.agent.loop import AgentLoop

    provider = MagicMock(spec=LLMProvider)
    provider.get_default_model.return_value = "test-model"
    provider.provider_name = "test-provider"
    provider.chat_stream_with_retry = AsyncMock(return_value=LLMResponse(content="ok"))
    loop = AgentLoop(
        bus=MessageBus(), provider=provider, workspace=tmp_path, model="test-model"
    )
    return loop


def _settings(
    *,
    native: bool,
    enabled: bool = True,
    configured: bool = True,
    native_for_audio_presets: bool = True,
):
    return SimpleNamespace(
        enabled=enabled,
        configured=configured,
        is_native=native,
        native_for_audio_presets=native_for_audio_presets,
    )


@contextmanager
def _transcription(
    loop, *, native: bool, enabled: bool = True, native_for_audio_presets: bool = True,
) -> Iterator[None]:
    with patch.object(
        type(loop),
        "_transcription_settings",
        return_value=_settings(
            native=native, enabled=enabled, native_for_audio_presets=native_for_audio_presets
        ),
    ):
        yield


def test_detect_audio_mime_from_magic_bytes() -> None:
    assert native_audio.detect_audio_mime(_OGG) == "audio/ogg"
    assert native_audio.detect_audio_mime(_WAV) == "audio/wav"
    assert native_audio.detect_audio_mime(b"ID3\x03\x00") == "audio/mpeg"
    assert native_audio.detect_audio_mime(b"\x00\x00\x00\x18ftypM4A ") == "audio/mp4"
    assert native_audio.detect_audio_mime(b"\x89PNG\r\n") is None


def test_audio_format_maps_to_openai_names() -> None:
    assert native_audio.audio_format("audio/ogg") == "ogg"
    assert native_audio.audio_format("audio/x-m4a") == "m4a"
    assert native_audio.audio_format("image/png") is None


def test_audio_placeholder_has_no_path() -> None:
    assert native_audio.audio_placeholder_text() == "[audio]"


def test_build_user_content_attaches_input_audio_block(tmp_path: Path) -> None:
    audio = _voice(tmp_path, payload=_WAV)

    content = ContextBuilder(tmp_path).build_user_content("послушай", None, [str(audio)])

    assert isinstance(content, list)
    blocks = [part for part in content if part.get("type") == "input_audio"]
    assert len(blocks) == 1
    assert blocks[0]["input_audio"]["data"] == base64.b64encode(_WAV).decode()
    assert blocks[0]["input_audio"]["format"] == "wav"
    assert content[-1] == {"type": "text", "text": "послушай"}
    assert all(str(audio) not in str(part.get("text", "")) for part in content)


def test_build_transcript_attaches_audio(tmp_path: Path) -> None:
    audio = _voice(tmp_path)

    messages = ContextBuilder(tmp_path).build_transcript(
        TranscriptInput(history=[], current_message="[voice]", audio=[str(audio)]),
        channel="websocket",
        workspace=tmp_path,
        include_memory=False,
    )

    assert [part.get("type") for part in messages[-1]["content"]][0] == "input_audio"


def test_split_media_attachments_respects_native_flag(tmp_path: Path) -> None:
    audio = _voice(tmp_path)
    doc = tmp_path / "notes.txt"
    doc.write_text("body", encoding="utf-8")

    content, images, audios = split_media_attachments(
        "hi", [str(audio), str(doc)], native_audio=True
    )
    assert audios == [str(audio)]
    assert images == []
    assert f"[Attachment: {doc}]" in content

    fallback, _, no_audio = split_media_attachments("hi", [str(audio)], native_audio=False)
    assert no_audio == []
    assert f"[Attachment: {audio}]" in fallback


def test_oversized_audio_is_not_inlined(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    audio = _voice(tmp_path)
    monkeypatch.setattr(native_audio, "NATIVE_AUDIO_MAX_BYTES", 8)

    _, _, audios = split_media_attachments("hi", [str(audio)], native_audio=True)

    assert audios == []


def test_native_provider_needs_no_api_key() -> None:
    assert get_transcription_provider("native") is not None
    config = Config()
    config.transcription.enabled = True
    config.transcription.provider = "native"

    effective = resolve_transcription_config(config)

    assert effective.is_native
    assert effective.configured


@pytest.mark.asyncio
async def test_native_mode_keeps_voice_out_of_attachments(tmp_path: Path) -> None:
    audio = _voice(tmp_path)
    loop = _loop(tmp_path)

    with _transcription(loop, native=True):
        content, images, audios = await loop._prepare_turn_media(
            f"[voice: {audio}]", [str(audio)]
        )

    assert audios == [str(audio)]
    assert images is None
    assert content == "[voice]"
    assert "[Attachment" not in content


@pytest.mark.asyncio
async def test_transcription_provider_converts_voice_to_text(tmp_path: Path) -> None:
    audio = _voice(tmp_path)
    loop = _loop(tmp_path)

    with (
        _transcription(loop, native=False),
        patch(
            "nanobot.agent.loop.transcribe_audio_file",
            AsyncMock(return_value=" проверяй "),
        ),
    ):
        content, images, audios = await loop._prepare_turn_media(
            f"[voice: {audio}]", [str(audio)]
        )

    assert content == "[voice: проверяй]"
    assert audios is None
    assert images is None
    assert "[Attachment" not in content


@pytest.mark.asyncio
async def test_stt_provider_steps_aside_for_a_preset_that_hears(tmp_path: Path) -> None:
    audio = _voice(tmp_path)
    loop = _loop(tmp_path)
    presets = {"hearing": SimpleNamespace(supports_audio=True)}

    with (
        _transcription(loop, native=False),
        patch(
            "nanobot.agent.loop.preset_helpers.configured_model_presets",
            return_value=presets,
        ),
        patch(
            "nanobot.agent.loop.transcribe_audio_file",
            AsyncMock(return_value="лишняя расшифровка"),
        ) as transcribe,
    ):
        content, _, audios = await loop._prepare_turn_media(
            f"[voice: {audio}]", [str(audio)], preset="hearing"
        )

    assert audios == [str(audio)]
    assert content == "[voice]"
    transcribe.assert_not_awaited()


@pytest.mark.asyncio
async def test_stt_provider_transcribes_for_a_deaf_preset(tmp_path: Path) -> None:
    audio = _voice(tmp_path)
    loop = _loop(tmp_path)
    presets = {"deaf": SimpleNamespace(supports_audio=False)}

    with (
        _transcription(loop, native=False),
        patch(
            "nanobot.agent.loop.preset_helpers.configured_model_presets",
            return_value=presets,
        ),
        patch(
            "nanobot.agent.loop.transcribe_audio_file",
            AsyncMock(return_value=" проверяй "),
        ),
    ):
        content, _, audios = await loop._prepare_turn_media(
            f"[voice: {audio}]", [str(audio)], preset="deaf"
        )

    assert audios is None
    assert content == "[voice: проверяй]"


@pytest.mark.asyncio
async def test_hybrid_can_be_switched_off(tmp_path: Path) -> None:
    audio = _voice(tmp_path)
    loop = _loop(tmp_path)
    presets = {"hearing": SimpleNamespace(supports_audio=True)}

    with (
        _transcription(loop, native=False, native_for_audio_presets=False),
        patch(
            "nanobot.agent.loop.preset_helpers.configured_model_presets",
            return_value=presets,
        ),
        patch(
            "nanobot.agent.loop.transcribe_audio_file",
            AsyncMock(return_value=" проверяй "),
        ),
    ):
        content, _, audios = await loop._prepare_turn_media(
            f"[voice: {audio}]", [str(audio)], preset="hearing"
        )

    assert audios is None
    assert content == "[voice: проверяй]"


@pytest.mark.asyncio
async def test_disabled_transcription_keeps_attachment(tmp_path: Path) -> None:
    audio = _voice(tmp_path)
    loop = _loop(tmp_path)

    with _transcription(loop, native=False, enabled=False):
        content, _, audios = await loop._prepare_turn_media(f"[voice: {audio}]", [str(audio)])

    assert audios is None
    assert f"[Attachment: {audio}]" in content


def test_declared_audio_support_comes_from_the_preset(tmp_path: Path) -> None:
    from nanobot.agent.loop import AgentLoop

    runtime = SimpleNamespace(model_preset="voice", model="m")
    presets = {"voice": SimpleNamespace(supports_audio=True), "deaf": SimpleNamespace(supports_audio=False)}

    with patch(
        "nanobot.agent.loop.preset_helpers.configured_model_presets", return_value=presets
    ):
        assert AgentLoop._declared_audio_support(runtime) is True
        runtime.model_preset = "deaf"
        assert AgentLoop._declared_audio_support(runtime) is False
        runtime.model_preset = "missing"
        assert AgentLoop._declared_audio_support(runtime) is False


@pytest.mark.asyncio
async def test_voice_on_deaf_preset_answers_without_model_call(tmp_path: Path) -> None:
    from nanobot.agent.loop import VOICE_UNSUPPORTED_MESSAGE

    audio = _voice(tmp_path)
    loop = _loop(tmp_path)

    with (
        _transcription(loop, native=True),
        patch.object(type(loop), "_declared_audio_support", return_value=False),
    ):
        try:
            result = await loop.process_direct(
                "", session_key="test:deaf", channel="websocket", chat_id="deaf",
                media=[str(audio)],
            )
        finally:
            await loop.aclose()

    assert result.content == VOICE_UNSUPPORTED_MESSAGE
    loop.provider.chat_stream_with_retry.assert_not_awaited()


@pytest.mark.asyncio
async def test_voice_on_audio_preset_reaches_the_model(tmp_path: Path) -> None:
    audio = _voice(tmp_path)
    loop = _loop(tmp_path)

    with (
        _transcription(loop, native=True),
        patch.object(type(loop), "_declared_audio_support", return_value=True),
    ):
        try:
            await loop.process_direct(
                "", session_key="test:hearing", channel="websocket", chat_id="hearing",
                media=[str(audio)],
            )
        finally:
            await loop.aclose()

    sent = loop.provider.chat_stream_with_retry.call_args.kwargs["messages"]
    last = sent[-1]["content"]
    assert isinstance(last, list)
    assert "input_audio" in [part.get("type") for part in last]
