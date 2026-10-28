"""Native audio attachments for chat requests.

With ``transcription.provider: native`` voice messages are not shipped to a
separate speech-to-text endpoint. The audio bytes are attached to the model
request itself as ``input_audio`` content blocks — the same way images travel
as ``image_url`` blocks — so whoever answers the chat request hears the voice.

Whether the model actually accepts audio is declared by the user in the model
preset (``supportsAudio``); nothing is probed at runtime.
"""

from __future__ import annotations

import base64
import mimetypes
from pathlib import Path
from typing import Any

# One request carries the whole file as base64, so an unbounded voice note would
# blow up the prompt. Bigger files stay an ``[Attachment: path]`` reference.
NATIVE_AUDIO_MAX_BYTES = 20 * 1024 * 1024

NATIVE_AUDIO_MIMES = frozenset({
    "audio/aac",
    "audio/flac",
    "audio/mp3",
    "audio/mp4",
    "audio/mpeg",
    "audio/ogg",
    "audio/opus",
    "audio/wav",
    "audio/webm",
    "audio/x-m4a",
    "audio/x-wav",
})

# OpenAI's ``input_audio.format`` is a short container name, not a MIME type.
_AUDIO_FORMATS = {
    "audio/aac": "aac",
    "audio/flac": "flac",
    "audio/mp3": "mp3",
    "audio/mp4": "m4a",
    "audio/mpeg": "mp3",
    "audio/ogg": "ogg",
    "audio/opus": "ogg",
    "audio/wav": "wav",
    "audio/webm": "webm",
    "audio/x-m4a": "m4a",
    "audio/x-wav": "wav",
}

_EXTENSION_MIMES = {
    ".aac": "audio/aac",
    ".flac": "audio/flac",
    ".m4a": "audio/mp4",
    ".mp3": "audio/mpeg",
    ".oga": "audio/ogg",
    ".ogg": "audio/ogg",
    ".opus": "audio/ogg",
    ".wav": "audio/wav",
    ".weba": "audio/webm",
    ".webm": "audio/webm",
}


def detect_audio_mime(data: bytes) -> str | None:
    """Best-effort audio MIME detection from the first bytes of *data*."""
    head = data[:12]
    if head[:4] == b"OggS":
        return "audio/ogg"
    if head[:4] == b"RIFF" and head[8:12] == b"WAVE":
        return "audio/wav"
    if head[:4] == b"fLaC":
        return "audio/flac"
    if head[4:8] == b"ftyp":
        return "audio/mp4"
    if head[:4] == b"\x1a\x45\xdf\xa3":
        return "audio/webm"
    if head[:3] == b"ID3" or (len(head) > 1 and head[0] == 0xFF and head[1] & 0xE0 == 0xE0):
        return "audio/mpeg"
    return None


def _guess_mime_from_path(path: Path) -> str | None:
    by_extension = _EXTENSION_MIMES.get(path.suffix.lower())
    if by_extension:
        return by_extension
    guessed = mimetypes.guess_type(path.name)[0]
    return guessed if is_native_audio_mime(guessed) else None


def is_native_audio_mime(mime: str | None) -> bool:
    """Whether *mime* can be attached as a native audio block."""
    if not mime:
        return False
    return mime.split(";", 1)[0].strip().lower() in NATIVE_AUDIO_MIMES


def audio_format(mime: str | None) -> str | None:
    """OpenAI ``input_audio.format`` value for *mime*, if supported."""
    if not mime:
        return None
    return _AUDIO_FORMATS.get(mime.split(";", 1)[0].strip().lower())


def detect_audio_file_mime(path: str | Path) -> str | None:
    """MIME type of an audio file, from magic bytes with an extension fallback."""
    p = Path(path)
    mime: str | None = None
    try:
        with p.open("rb") as handle:
            mime = detect_audio_mime(handle.read(16))
    except OSError:
        mime = None
    return mime or _guess_mime_from_path(p)


def is_native_audio_file(path: str | Path) -> bool:
    """Whether *path* is an audio file small enough to inline in a request."""
    p = Path(path)
    if not p.is_file() or not is_native_audio_mime(detect_audio_file_mime(p)):
        return False
    try:
        return p.stat().st_size <= NATIVE_AUDIO_MAX_BYTES
    except OSError:
        return False


def audio_placeholder_text() -> str:
    """Pathless marker for an audio part.

    The file path stays out of the transcript on purpose: the audio itself is a
    request part, and a path would only invite the model to read it with tools.
    """
    return "[audio]"


def build_audio_content_blocks(raw: bytes, mime: str, path: str) -> list[dict[str, Any]]:
    """Build a native ``input_audio`` block plus its pathless text marker."""
    fmt = audio_format(mime) or "wav"
    b64 = base64.b64encode(raw).decode()
    return [
        {
            "type": "input_audio",
            "input_audio": {"data": b64, "format": fmt},
            "_meta": {"path": path, "mime": mime},
        },
        {"type": "text", "text": audio_placeholder_text()},
    ]
