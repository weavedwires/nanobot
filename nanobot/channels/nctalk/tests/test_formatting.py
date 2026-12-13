"""Тесты разбиения длинного ответа на сообщения."""

from __future__ import annotations

from ..formatting import split_message


def test_short_text_stays_whole() -> None:
    assert split_message("привет", 100) == ["привет"]


def test_empty_text_gives_nothing() -> None:
    assert split_message("", 100) == []


def test_limit_zero_disables_splitting() -> None:
    assert split_message("раз " * 100, 0) == ["раз " * 100]


def test_splits_on_paragraph_boundary() -> None:
    text = "первый абзац\n\nвторой абзац"

    assert split_message(text, 15) == ["первый абзац", "второй абзац"]


def test_splits_on_line_boundary() -> None:
    text = "строка один\nстрока два\nстрока три"

    chunks = split_message(text, 14)

    assert chunks == ["строка один", "строка два", "строка три"]


def test_hard_cut_when_no_separators() -> None:
    chunks = split_message("x" * 25, 10)

    assert chunks == ["x" * 10, "x" * 10, "x" * 5]


def test_ignores_early_separator() -> None:
    text = "a\n" + "y" * 30

    chunks = split_message(text, 20)

    assert all(len(chunk) <= 20 for chunk in chunks)
    assert "".join(chunks).replace("\n", "") == ("a" + "y" * 30)


def test_every_chunk_fits_limit() -> None:
    text = ("слово " * 500).strip()

    chunks = split_message(text, 64)

    assert all(len(chunk) <= 64 for chunk in chunks)
    assert len(" ".join(chunks).split()) == 500
