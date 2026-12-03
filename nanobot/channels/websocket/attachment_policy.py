import re
from dataclasses import dataclass


@dataclass(frozen=True)
class AttachmentIngressLimits:
    max_count: int = 4
    max_file_bytes: int = 6 * 1024 * 1024
    max_total_bytes: int = 24 * 1024 * 1024


MAX_VIDEOS_PER_MESSAGE = 1
MAX_VIDEO_BYTES = 20 * 1024 * 1024

# A 20 MiB upload takes about 168 seconds at 1 Mbps. Keep a finite total
# budget with room for contention, but release stalled uploads promptly.
UPLOAD_TIMEOUT_SECONDS = 300.0
UPLOAD_IDLE_TIMEOUT_SECONDS = 30.0
UPLOAD_REQUEST_TIMEOUT_SECONDS = 315.0

OPAQUE_MIME = "application/octet-stream"

# Every file type is accepted: an upload is bounded by count and bytes, never by
# a registry that would reject the first format it has not heard of. The media
# type still decides the video budget and the stored extension, so a malformed
# or missing one degrades to an opaque file instead of failing the upload.
_MIME_ESSENCE = re.compile(r"[a-z0-9][a-z0-9!#$&^_.+-]{0,63}/[a-z0-9][a-z0-9!#$&^_.+-]{0,63}")


def upload_mime(value: str | None) -> str:
    """The bare, lowercased media type of an upload, without parameters."""
    essence = (value or "").split(";", 1)[0].strip().lower()
    return essence if _MIME_ESSENCE.fullmatch(essence) else OPAQUE_MIME


def is_video_mime(value: str | None) -> bool:
    return upload_mime(value).startswith("video/")


def validate_attachment_batch(
    mimes: list[str], *, limits: AttachmentIngressLimits,
) -> None:
    """Apply count limits without imposing an upload budget or a format gate."""
    videos = sum(is_video_mime(mime) for mime in mimes)
    if videos > MAX_VIDEOS_PER_MESSAGE or len(mimes) - videos > limits.max_count:
        raise ValueError("Too many attachments")


def validate_upload_size(mime: str, size: int, *, limits: AttachmentIngressLimits) -> None:
    if isinstance(size, bool) or size <= 0:
        raise ValueError("Empty files cannot be uploaded")
    limit = MAX_VIDEO_BYTES if is_video_mime(mime) else limits.max_file_bytes
    if size > limit:
        maximum = f"{limit / (1024 * 1024):g} MiB" if limit >= 1024 * 1024 else f"{limit:,} bytes"
        raise ValueError(f"Attachment exceeds the {maximum} upload limit ({size:,} bytes)")


def validate_upload_batch(
    items: list[tuple[str, int]], *, limits: AttachmentIngressLimits,
) -> None:
    """Upload ownership alone incurs per-file and cumulative byte limits."""
    validate_attachment_batch([mime for mime, _ in items], limits=limits)
    for mime, size in items:
        validate_upload_size(mime, size, limits=limits)
    total = sum(size for mime, size in items if not is_video_mime(mime))
    if total > limits.max_total_bytes:
        raise ValueError(f"Uploaded attachments exceed the total upload limit ({total:,} bytes; maximum {limits.max_total_bytes:,} bytes)")
