"""Remote script for ssh direct mode: run as `python3 - <base64 json>` with this file on stdin.

EditFileTool and ApplyPatchTool semantics, self-contained and stdlib-only, so an
edit happens on the server instead of downloading the file and uploading it back.
"""

from __future__ import annotations

import base64
import difflib
import json
import sys
from itertools import accumulate
from pathlib import Path

_QUOTE_TABLE = str.maketrans({
    "\u2018": "'", "\u2019": "'",
    "\u201c": '"', "\u201d": '"',
    "'": "'", '"': '"',
})

_MARKDOWN_EXTS = frozenset({".md", ".mdx", ".markdown"})


class _PatchError(ValueError):
    pass


class _MatchSpan:
    __slots__ = ("start", "end", "text", "line")

    def __init__(self, start: int, end: int, text: str, line: int) -> None:
        self.start = start
        self.end = end
        self.text = text
        self.line = line


def _normalize_quotes(value: str) -> str:
    return value.translate(_QUOTE_TABLE)


def _curly_double_quotes(text: str) -> str:
    parts: list[str] = []
    opening = True
    for ch in text:
        if ch == '"':
            parts.append("\u201c" if opening else "\u201d")
            opening = not opening
        else:
            parts.append(ch)
    return "".join(parts)


def _curly_single_quotes(text: str) -> str:
    parts: list[str] = []
    opening = True
    for i, ch in enumerate(text):
        if ch != "'":
            parts.append(ch)
            continue
        prev_ch = text[i - 1] if i > 0 else ""
        next_ch = text[i + 1] if i + 1 < len(text) else ""
        if prev_ch.isalnum() and next_ch.isalnum():
            parts.append("\u2019")
            continue
        parts.append("\u2018" if opening else "\u2019")
        opening = not opening
    return "".join(parts)


def _preserve_quote_style(old_text: str, actual_text: str, new_text: str) -> str:
    if _normalize_quotes(old_text.strip()) != _normalize_quotes(actual_text.strip()) or old_text == actual_text:
        return new_text
    styled = new_text
    if any(ch in actual_text for ch in ("\u201c", "\u201d")) and '"' in styled:
        styled = _curly_double_quotes(styled)
    if any(ch in actual_text for ch in ("\u2018", "\u2019")) and "'" in styled:
        styled = _curly_single_quotes(styled)
    return styled


def _leading_ws(line: str) -> str:
    return line[: len(line) - len(line.lstrip(" \t"))]


def _reindent_like_match(old_text: str, actual_text: str, new_text: str) -> str:
    old_lines = old_text.removesuffix("\n").split("\n")
    actual_lines = actual_text.removesuffix("\n").split("\n")
    if len(old_lines) != len(actual_lines):
        return new_text
    comparable = [
        (old_line, actual_line)
        for old_line, actual_line in zip(old_lines, actual_lines)
        if old_line.strip() and actual_line.strip()
    ]
    if not comparable or any(
        _normalize_quotes(old_line.strip()) != _normalize_quotes(actual_line.strip())
        for old_line, actual_line in comparable
    ):
        return new_text
    old_ws = _leading_ws(comparable[0][0])
    actual_ws = _leading_ws(comparable[0][1])
    if actual_ws == old_ws:
        return new_text
    if old_ws:
        if not actual_ws.startswith(old_ws):
            return new_text
        delta = actual_ws[len(old_ws):]
    else:
        delta = actual_ws
    if not delta:
        return new_text
    return "\n".join((delta + line) if line else line for line in new_text.split("\n"))


def _match_end_line(match: _MatchSpan) -> int:
    comparable = match.text[:-1] if match.text.endswith("\n") else match.text
    return match.line + comparable.count("\n")


def _match_covers_line(match: _MatchSpan, line: int) -> bool:
    return match.line <= line <= _match_end_line(match)


def _find_literal_matches(content: str, search_text: str, needle: str) -> list[_MatchSpan]:
    matches: list[_MatchSpan] = []
    start = previous = 0
    line = 1
    size = len(needle)
    step = size or 1
    while (idx := search_text.find(needle, start)) != -1:
        line += content.count("\n", previous, idx)
        end = idx + size
        matches.append(_MatchSpan(idx, end, content[idx:end], line))
        previous = idx
        start = idx + step
    return matches


def _find_trim_matches(
    content: str, old_text: str, *, normalize_quotes: bool = False,
) -> list[_MatchSpan]:
    old_lines = old_text.splitlines()
    if not old_lines:
        return []
    content_lines = content.splitlines(keepends=True)
    if len(content_lines) < len(old_lines):
        return []
    offsets = list(accumulate(map(len, content_lines), initial=0))
    if normalize_quotes:
        stripped_old = [_normalize_quotes(line.strip()) for line in old_lines]
    else:
        stripped_old = [line.strip() for line in old_lines]
    matches: list[_MatchSpan] = []
    window_size = len(stripped_old)
    for i in range(len(content_lines) - window_size + 1):
        window = content_lines[i : i + window_size]
        if normalize_quotes:
            comparable = [_normalize_quotes(line.strip()) for line in window]
        else:
            comparable = [line.strip() for line in window]
        if comparable != stripped_old:
            continue
        start = offsets[i]
        end = offsets[i + window_size]
        if not old_text.endswith("\n") and content_lines[i + window_size - 1].endswith("\n"):
            end -= 1
        matches.append(_MatchSpan(start=start, end=end, text=content[start:end], line=i + 1))
    return matches


def _find_matches(content: str, old_text: str) -> list[_MatchSpan]:
    return (
        _find_literal_matches(content, content, old_text)
        or _find_trim_matches(content, old_text)
        or _find_trim_matches(content, old_text, normalize_quotes=True)
        or _find_literal_matches(content, _normalize_quotes(content), _normalize_quotes(old_text))
    )


def _strip_trailing_ws(text: str, *, preserve_last_line: bool = False) -> str:
    lines = text.split("\n")
    return "\n".join(
        line if preserve_last_line and i == len(lines) - 1 else line.rstrip()
        for i, line in enumerate(lines)
    )


def _counts(before: str, after: str) -> tuple[int, int]:
    left = before.replace("\r\n", "\n").splitlines()
    right = after.replace("\r\n", "\n").splitlines()
    matcher = difflib.SequenceMatcher(None, left, right, autojunk=False)
    added = deleted = 0
    for tag, i1, i2, j1, j2 in matcher.get_opcodes():
        if tag in ("replace", "delete"):
            deleted += i2 - i1
        if tag in ("replace", "insert"):
            added += j2 - j1
    return added, deleted


def _summary(path: str, before: str, after: str, *, created: bool = False) -> str:
    added, deleted = _counts(before, after)
    action = "add" if created else "update"
    stats = f" (+{added}/-{deleted})" if added or deleted else ""
    return f"Patch applied:\n- {action} {path}{stats}"


def edit_file(args: dict) -> str:
    path = args.get("path")
    if not path:
        return "Error editing file: Unknown path"
    old_text = args.get("old_text")
    new_text = args.get("new_text")
    if old_text is None:
        return "Error editing file: Unknown old_text"
    if new_text is None:
        return "Error editing file: Unknown new_text"
    replace_all = bool(args.get("replace_all", False))
    occurrence = args.get("occurrence")
    line_hint = args.get("line_hint")
    expected = args.get("expected_replacements")
    if occurrence is not None and int(occurrence) < 1:
        return "Error: occurrence must be >= 1."
    if line_hint is not None and int(line_hint) < 1:
        return "Error: line_hint must be >= 1."
    if expected is not None and int(expected) < 1:
        return "Error: expected_replacements must be >= 1."

    fp = Path(str(path)).expanduser()
    exists = fp.exists()
    if exists and old_text == new_text:
        return "Error: new_text must be different from old_text."
    if not exists:
        if old_text == "":
            fp.parent.mkdir(parents=True, exist_ok=True)
            fp.write_text(new_text, encoding="utf-8")
            return _summary(str(fp), "", new_text, created=True)
        return f"Error: File not found: {path}"

    try:
        raw = fp.read_bytes()
        content = raw.decode("utf-8")
    except PermissionError as exc:
        return f"Error: {exc}"
    except UnicodeDecodeError:
        return f"Error editing file: file is not UTF-8 text: {path}"

    if old_text == "":
        if content.strip():
            return f"Error: Cannot create file — {path} already exists and is not empty."
        fp.write_text(new_text, encoding="utf-8")
        return _summary(str(fp), content, new_text)

    uses_crlf = b"\r\n" in raw
    content = content.replace("\r\n", "\n")
    norm_old = old_text.replace("\r\n", "\n")
    matches = _find_matches(content, norm_old)
    if not matches:
        return f"Error: old_text not found in {path}. Re-read the file and copy the exact text."
    count = len(matches)
    if replace_all and occurrence is not None:
        return "Error: occurrence cannot be used with replace_all=true."
    if replace_all and line_hint is not None:
        return "Error: line_hint cannot be used with replace_all=true."
    if occurrence is not None and line_hint is not None:
        return "Error: line_hint cannot be used with occurrence."
    if occurrence is not None and occurrence > count:
        return f"Error: occurrence {occurrence} is out of range; old_text appears {count} time(s)."
    if count > 1 and not replace_all and occurrence is None and line_hint is None:
        line_numbers = [match.line for match in matches]
        preview = ", ".join(f"line {n}" for n in line_numbers[:3])
        if len(line_numbers) > 3:
            preview += ", ..."
        location_hint = f" at {preview}" if preview else ""
        return (
            f"Warning: old_text appears {count} times{location_hint}. "
            "Provide more context, set occurrence to choose one match, or set replace_all=true."
        )

    norm_new = new_text.replace("\r\n", "\n")
    if replace_all:
        selected = matches
    elif occurrence is not None:
        selected = [matches[int(occurrence) - 1]]
    elif line_hint is not None:
        candidates = [match for match in matches if _match_covers_line(match, int(line_hint))]
        if not candidates:
            locations = ", ".join(f"line {match.line}" for match in matches[:3])
            if len(matches) > 3:
                locations += ", ..."
            return (
                f"Error: line_hint {line_hint} does not match the old_text location. "
                f"old_text appears at {locations}. Re-read the intended region and copy old_text that covers the target line."
            )
        if len(candidates) > 1:
            return (
                f"Error: line_hint {line_hint} is ambiguous; "
                f"old_text appears {len(candidates)} times on that line."
            )
        selected = candidates
    else:
        selected = [matches[0]]
    if expected is not None and len(selected) != int(expected):
        return f"Error: expected {expected} replacements but would make {len(selected)}."

    new_content = content
    for match in reversed(selected):
        replacement = norm_new
        if fp.suffix.lower() not in _MARKDOWN_EXTS:
            line_end = content.find("\n", match.end)
            if line_end == -1:
                line_end = len(content)
            replacement = _strip_trailing_ws(
                replacement, preserve_last_line=bool(content[match.end:line_end].strip()),
            )
        replacement = _preserve_quote_style(norm_old, match.text, replacement)
        replacement = _reindent_like_match(norm_old, match.text, replacement)
        end = match.end
        if (
            replacement == ""
            and (match.start == 0 or content[match.start - 1] == "\n")
            and not match.text.endswith("\n")
            and content[end:end + 1] == "\n"
        ):
            end += 1
        new_content = new_content[: match.start] + replacement + new_content[end:]
    if uses_crlf:
        new_content = new_content.replace("\n", "\r\n")
    try:
        fp.write_bytes(new_content.encode("utf-8"))
    except OSError as exc:
        return f"Error editing file: {exc}"
    return _summary(str(fp), content, new_content)


def _validate_patch_path(path: object) -> str:
    if not isinstance(path, str):
        raise _PatchError("path required for edit")
    normalized = path.strip()
    if not normalized:
        raise _PatchError("patch path cannot be empty")
    if "\0" in normalized:
        raise _PatchError(f"patch path contains a null byte: {path!r}")
    return normalized


def apply_patch(args: dict) -> str:
    edits = args.get("edits")
    dry_run = bool(args.get("dry_run", False))
    try:
        if not edits:
            raise _PatchError("must provide edits")
        writes: dict[str, str] = {}
        originals: dict[str, str | None] = {}
        for edit_value in edits:
            if not isinstance(edit_value, dict):
                raise _PatchError("each edit must be an object")
            path = _validate_patch_path(edit_value.get("path"))
            action = edit_value.get("action")
            if not isinstance(action, str):
                raise _PatchError(f"action required for edit: {path}")
            fp = Path(path).expanduser()
            key = str(fp)
            if action not in ("add", "replace"):
                raise _PatchError(f"unknown action: {action}")
            old_text = edit_value.get("old_text") or ""
            if action == "replace" and not old_text:
                raise _PatchError(f"old_text required for replace: {path}")
            new_text = edit_value.get("new_text")
            if new_text is None:
                raise _PatchError(f"new_text required for {action}: {path}")
            content = writes.get(key)
            if content is None:
                if fp.exists():
                    try:
                        content = fp.read_bytes().decode("utf-8")
                    except UnicodeDecodeError:
                        raise _PatchError(f"file is not UTF-8 text: {path}")
                elif action == "replace":
                    raise _PatchError(f"file to update does not exist: {path}")
                originals[key] = content
                if content is None:
                    content = ""
            norm_content = content.replace("\r\n", "\n")
            if action == "add":
                norm_new = new_text.replace("\r\n", "\n")
                if norm_content and norm_new and not norm_content.endswith("\n") and not norm_new.startswith("\n"):
                    norm_content += "\n"
                updated = norm_content + norm_new
            else:
                norm_old = old_text.replace("\r\n", "\n")
                pos = norm_content.find(norm_old)
                if pos < 0:
                    raise _PatchError(f"old_text not found in {path}")
                if norm_content.find(norm_old, pos + 1) >= 0:
                    raise _PatchError(f"old_text appears multiple times in {path}")
                updated = (
                    norm_content[:pos]
                    + new_text.replace("\r\n", "\n")
                    + norm_content[pos + len(norm_old):]
                )
            if updated and not updated.endswith("\n"):
                updated += "\n"
            writes[key] = updated.replace("\n", "\r\n") if "\r\n" in content else updated

        summaries: list[str] = []
        for key, content in writes.items():
            original = originals[key]
            action_name = "add" if original is None else "update"
            added, deleted = _counts(original or "", content)
            stats = f" (+{added}/-{deleted})" if added or deleted else ""
            summaries.append(f"- {action_name} {key}{stats}")
        header = "Patch dry-run succeeded:\n" if dry_run else "Patch applied:\n"
        if not dry_run:
            for key, content in writes.items():
                fp = Path(key)
                fp.parent.mkdir(parents=True, exist_ok=True)
                fp.write_bytes(content.encode("utf-8"))
        return header + "\n".join(summaries)
    except PermissionError as exc:
        return f"Error: {exc}"
    except _PatchError as exc:
        return f"Error applying patch: {exc}"
    except Exception as exc:
        return f"Error applying patch: {exc}"


def main() -> int:
    if len(sys.argv) < 2:
        print("Error: missing task payload")
        return 2
    task = json.loads(base64.b64decode(sys.argv[1]).decode("utf-8"))
    tool = task.get("tool")
    arguments = task.get("arguments") or {}
    try:
        if tool == "edit_file":
            result = edit_file(arguments)
        elif tool == "apply_patch":
            result = apply_patch(arguments)
        else:
            result = f"Error: unknown tool: {tool}"
    except Exception as exc:
        result = f"Error: {exc}"
    print(result)
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
