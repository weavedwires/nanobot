"""Разбиение длинного ответа на сообщения под лимит беседы.

Бот Nextcloud Talk не умеет редактировать сообщения, поэтому длинный текст
уходит несколькими сообщениями. Режем по границам абзацев, строк и слов,
чтобы не рвать markdown-разметку посреди строки.
"""

from __future__ import annotations

# Минимальная доля лимита, которую должен заполнить сегмент: если разрыв
# находится слишком рано, режем жёстко по лимиту — иначе на «\n» в начале
# текста получится вагон пустых сообщений.
MIN_FILL = 0.5

_SEPARATORS = ("\n\n", "\n", " ")


def _cut_index(window: str) -> int:
    floor = int(len(window) * MIN_FILL)
    for separator in _SEPARATORS:
        index = window.rfind(separator)
        if index >= floor > 0:
            return index + len(separator)
    return len(window)


def split_message(text: str, limit: int) -> list[str]:
    """Разбить текст на куски не длиннее ``limit`` символов."""
    if not text:
        return []
    if limit <= 0 or len(text) <= limit:
        return [text]

    chunks: list[str] = []
    rest = text
    while len(rest) > limit:
        cut = _cut_index(rest[:limit])
        chunk = rest[:cut].rstrip()
        if chunk:
            chunks.append(chunk)
        rest = rest[cut:].lstrip("\n")
    if rest:
        chunks.append(rest)
    return chunks


__all__ = ["split_message"]
