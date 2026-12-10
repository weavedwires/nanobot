"""Audio duration from container headers, without decoding or ffmpeg.

Transcription uploads need a timeout that matches the recording: a voice note
of ninety minutes takes minutes to upload, not the sixty seconds a fixed
timeout allows. Only the header bytes are read, so this stays cheap even for
large files.

``audio_duration_sec`` returns ``None`` when the container is not understood;
callers fall back to a size-based upper bound instead of giving up.
"""

from __future__ import annotations

import struct
from pathlib import Path

_OPUS_RATE = 48000
# A spoken-word opus stream never goes below this, so the size gives an upper
# bound on duration for containers whose headers we cannot read (webm, others).
_SPEECH_FLOOR_BPS = 16000
_MPEG1_LAYER3_KBPS = (0, 32, 40, 48, 56, 64, 80, 96, 112, 128, 160, 192, 224, 256, 320, 0)
_MPEG1_RATES = (44100, 48000, 32000, 0)
_MPEG2_RATES = (22050, 24000, 16000, 0)
_MPEG2_LAYER3_KBPS = (0, 8, 16, 24, 32, 40, 48, 56, 64, 80, 96, 112, 128, 144, 160, 0)


def audio_duration_sec(path: str | Path) -> float | None:
    """Duration in seconds, or ``None`` when the container is not understood."""
    try:
        data = Path(path).read_bytes()
    except OSError:
        return None
    if not data:
        return None
    for parser in (_ogg_duration, _wav_duration, _mp4_duration, _mp3_duration):
        duration = parser(data)
        if duration and duration > 0:
            return duration
    return None


def audio_duration_upper_bound_sec(path: str | Path) -> float | None:
    """Duration from the header, else the most the file could hold at speech bitrates."""
    duration = audio_duration_sec(path)
    if duration:
        return duration
    try:
        size = Path(path).stat().st_size
    except OSError:
        return None
    return (size * 8) / _SPEECH_FLOOR_BPS if size else None


def _ogg_duration(data: bytes) -> float | None:
    i = 0
    last_granule: int | None = None
    identification: bytes | None = None
    while True:
        start = data.find(b"OggS", i)
        if start < 0 or start + 27 > len(data):
            break
        granule = struct.unpack_from("<q", data, start + 6)[0]
        segments = data[start + 26]
        header_len = 27 + segments
        if start + header_len > len(data):
            break
        body_len = sum(data[start + 27:start + header_len])
        if identification is None and body_len:
            identification = data[start + header_len:start + header_len + 16]
        if granule >= 0:
            last_granule = granule
        i = start + header_len + body_len
    if last_granule is None:
        return None
    if identification and identification.startswith(b"\x01vorbis"):
        rate = struct.unpack_from("<I", identification, 12)[0] if len(identification) >= 16 else 0
        return last_granule / rate if rate else None
    return last_granule / _OPUS_RATE


def _wav_duration(data: bytes) -> float | None:
    if not data.startswith(b"RIFF") or data[8:12] != b"WAVE":
        return None
    pos = 12
    byte_rate = 0
    while pos + 8 <= len(data):
        chunk_id = data[pos:pos + 4]
        size = struct.unpack_from("<I", data, pos + 4)[0]
        body = pos + 8
        if chunk_id == b"fmt " and size >= 12 and body + 12 <= len(data):
            byte_rate = struct.unpack_from("<I", data, body + 8)[0]
        elif chunk_id == b"data":
            if byte_rate:
                available = min(size, len(data) - body)
                return available / byte_rate
            return None
        pos = body + size + (size & 1)
    return None


def _mp4_duration(data: bytes) -> float | None:
    moov = data.find(b"moov")
    if moov < 0:
        return None
    mvhd = data.find(b"mvhd", moov)
    if mvhd < 0 or mvhd + 24 > len(data):
        return None
    version = data[mvhd + 4]
    # ``mvhd`` payload starts at q: version+flags, then creation/modification.
    q = mvhd + 8
    if version == 1:
        if q + 28 > len(data):
            return None
        timescale = struct.unpack_from(">I", data, q + 16)[0]
        duration = struct.unpack_from(">Q", data, q + 20)[0]
    else:
        if q + 16 > len(data):
            return None
        timescale = struct.unpack_from(">I", data, q + 8)[0]
        duration = struct.unpack_from(">I", data, q + 12)[0]
    if not timescale:
        return None
    return duration / timescale


def _mp3_duration(data: bytes) -> float | None:
    start = _id3_end(data)
    while start + 4 <= len(data):
        header = data[start:start + 4]
        if header[0] != 0xFF or (header[1] & 0xE0) != 0xE0:
            start += 1
            continue
        parsed = _mp3_frame_header(header)
        if parsed is None:
            start += 1
            continue
        bitrate_kbps, sample_rate = parsed
        xing = data.find(b"Xing", start, start + 200)
        if xing < 0:
            xing = data.find(b"Info", start, start + 200)
        if xing > 0 and xing + 12 <= len(data):
            flags = struct.unpack_from(">I", data, xing + 4)[0]
            if flags & 0x1:
                frames = struct.unpack_from(">I", data, xing + 8)[0]
                if frames and sample_rate:
                    return frames * 1152 / sample_rate
        audio_bytes = max(0, len(data) - start)
        if bitrate_kbps:
            return audio_bytes * 8 / (bitrate_kbps * 1000)
        return None
    return None


def _id3_end(data: bytes) -> int:
    if not data.startswith(b"ID3") or len(data) < 10:
        return 0
    size = (
        ((data[6] & 0x7F) << 21)
        | ((data[7] & 0x7F) << 14)
        | ((data[8] & 0x7F) << 7)
        | (data[9] & 0x7F)
    )
    footer = 10 if data[5] & 0x10 else 0
    return 10 + size + footer


def _mp3_frame_header(header: bytes) -> tuple[int, int] | None:
    version_bits = (header[1] >> 3) & 0x3
    layer_bits = (header[1] >> 1) & 0x3
    if version_bits == 1 or layer_bits != 1:
        return None
    bitrate_index = (header[2] >> 4) & 0xF
    rate_index = (header[2] >> 2) & 0x3
    if bitrate_index == 0:
        return None
    if version_bits == 3:
        return _MPEG1_LAYER3_KBPS[bitrate_index], _MPEG1_RATES[rate_index]
    return _MPEG2_LAYER3_KBPS[bitrate_index], _MPEG2_RATES[rate_index]
