from __future__ import annotations

import asyncio
import os
import sys
from pathlib import Path

import pytest

from nanobot.computer.ssh_backend import SshBackend
from nanobot.config.schema import ComputerConnectionConfig

pytestmark = pytest.mark.skipif(
    sys.platform != "linux",
    reason="the fake ssh runs GNU find/grep locally",
)


def _backend(tmp_path: Path, monkeypatch) -> SshBackend:
    bin_dir = tmp_path / "bin"
    bin_dir.mkdir()
    script = bin_dir / "ssh"
    script.write_text(
        "#!/bin/sh\n"
        "while [ $# -gt 0 ]; do\n"
        "  case \"$1\" in\n"
        "    -T|-q|-4|-6) shift ;;\n"
        "    -i|-o|-p|-l|-F) shift 2 ;;\n"
        "    *) break ;;\n"
        "  esac\n"
        "done\n"
        "shift\n"
        "exec bash -c \"$*\"\n",
        encoding="utf-8",
    )
    script.chmod(0o755)
    monkeypatch.setenv("PATH", f"{bin_dir}:{os.environ['PATH']}")
    conn = ComputerConnectionConfig(type="ssh", mode="connect", host="box", user="u")
    return SshBackend("box", conn)


def _call(backend: SshBackend, tool: str, **arguments) -> str:
    return asyncio.run(backend.call(tool, arguments))


def test_exec_runs_the_command_and_reports_exit_code(tmp_path: Path, monkeypatch) -> None:
    backend = _backend(tmp_path, monkeypatch)

    result = _call(backend, "exec", command="printf out; printf err >&2; exit 3")

    assert "out" in result
    assert "err" in result
    assert "Exit code: 3" in result


def test_exec_respects_workdir(tmp_path: Path, monkeypatch) -> None:
    backend = _backend(tmp_path, monkeypatch)
    work = tmp_path / "work"
    work.mkdir()

    result = _call(backend, "exec", command="pwd", workdir=str(work))

    assert str(work) in result


def test_write_and_read_file_roundtrip(tmp_path: Path, monkeypatch) -> None:
    backend = _backend(tmp_path, monkeypatch)
    target = tmp_path / "dir" / "note.txt"

    written = _call(backend, "write_file", path=str(target), content="alpha\nbeta\n")
    read = _call(backend, "read_file", path=str(target))

    assert "Successfully wrote" in written
    assert target.read_text(encoding="utf-8") == "alpha\nbeta\n"
    assert "alpha" in read and "beta" in read


def test_read_file_reports_a_missing_file(tmp_path: Path, monkeypatch) -> None:
    backend = _backend(tmp_path, monkeypatch)

    result = _call(backend, "read_file", path=str(tmp_path / "absent.txt"))

    assert "Error: File not found" in result


def test_edit_file_replaces_text(tmp_path: Path, monkeypatch) -> None:
    backend = _backend(tmp_path, monkeypatch)
    target = tmp_path / "code.py"
    target.write_text("value = 1\n", encoding="utf-8")

    result = _call(
        backend, "edit_file", path=str(target), old_text="= 1", new_text="= 2",
    )

    assert target.read_text(encoding="utf-8") == "value = 2\n"
    assert "Error" not in result


def test_edit_and_patch_run_on_the_remote_without_downloading(tmp_path: Path, monkeypatch) -> None:
    backend = _backend(tmp_path, monkeypatch)

    def no_download(*_args, **_kwargs):
        raise AssertionError("edits must not download the file")

    monkeypatch.setattr(backend, "_download", no_download)
    target = tmp_path / "code.py"
    target.write_text("value = 1\n", encoding="utf-8")

    edited = _call(backend, "edit_file", path=str(target), old_text="= 1", new_text="= 2")

    assert "Patch applied" in edited
    assert target.read_text(encoding="utf-8") == "value = 2\n"

    patched = _call(
        backend, "apply_patch",
        edits=[{"path": str(target), "action": "replace", "old_text": "= 2", "new_text": "= 3"}],
    )

    assert "Patch applied" in patched
    assert target.read_text(encoding="utf-8") == "value = 3\n"


def test_edit_handles_a_large_new_text_over_stdin(tmp_path: Path, monkeypatch) -> None:
    backend = _backend(tmp_path, monkeypatch)
    target = tmp_path / "big.txt"
    target.write_text("BODY\n", encoding="utf-8")
    big = "x" * 200_000

    _call(backend, "edit_file", path=str(target), old_text="BODY", new_text=big)

    assert target.read_text(encoding="utf-8") == big + "\n"


def test_edit_falls_back_when_python3_is_missing(tmp_path: Path, monkeypatch) -> None:
    backend = _backend(tmp_path, monkeypatch)
    python = tmp_path / "bin" / "python3"
    python.write_text("#!/bin/sh\nexit 127\n", encoding="utf-8")
    python.chmod(0o755)
    target = tmp_path / "code.py"
    target.write_text("value = 1\n", encoding="utf-8")

    result = _call(backend, "edit_file", path=str(target), old_text="= 1", new_text="= 2")

    assert "Error" not in result
    assert target.read_text(encoding="utf-8") == "value = 2\n"


def test_edit_file_failure_leaves_the_file(tmp_path: Path, monkeypatch) -> None:
    backend = _backend(tmp_path, monkeypatch)
    target = tmp_path / "code.py"
    target.write_text("value = 1\n", encoding="utf-8")

    result = _call(
        backend, "edit_file", path=str(target), old_text="absent", new_text="x",
    )

    assert "Error" in result or "not found" in result.lower()
    assert target.read_text(encoding="utf-8") == "value = 1\n"


def test_apply_patch_edits_and_adds_files(tmp_path: Path, monkeypatch) -> None:
    backend = _backend(tmp_path, monkeypatch)
    existing = tmp_path / "a.txt"
    existing.write_text("one\ntwo\n", encoding="utf-8")
    added = tmp_path / "new" / "b.txt"

    result = _call(
        backend,
        "apply_patch",
        edits=[
            {"path": str(existing), "action": "replace", "old_text": "two", "new_text": "three"},
            {"path": str(added), "action": "add", "new_text": "fresh\n"},
        ],
    )

    assert "Error" not in result
    assert existing.read_text(encoding="utf-8") == "one\nthree\n"
    assert added.read_text(encoding="utf-8") == "fresh\n"


def test_list_dir_shows_entries_and_skips_noise(tmp_path: Path, monkeypatch) -> None:
    backend = _backend(tmp_path, monkeypatch)
    (tmp_path / "sub").mkdir()
    (tmp_path / "a.txt").write_text("x", encoding="utf-8")
    (tmp_path / ".git").mkdir()

    result = _call(backend, "list_dir", path=str(tmp_path))

    assert "📁 sub" in result
    assert "📄 a.txt" in result
    assert ".git" not in result


def test_list_dir_recursive_and_missing(tmp_path: Path, monkeypatch) -> None:
    backend = _backend(tmp_path, monkeypatch)
    (tmp_path / "sub").mkdir()
    (tmp_path / "sub" / "deep.txt").write_text("x", encoding="utf-8")

    recursive = _call(backend, "list_dir", path=str(tmp_path), recursive=True)
    missing = _call(backend, "list_dir", path=str(tmp_path / "absent"))

    assert "sub/deep.txt" in recursive
    assert "Error: Directory not found" in missing


def test_find_files_filters_by_query_and_type(tmp_path: Path, monkeypatch) -> None:
    backend = _backend(tmp_path, monkeypatch)
    (tmp_path / "src").mkdir()
    (tmp_path / "src" / "app.py").write_text("", encoding="utf-8")
    (tmp_path / "src" / "notes.md").write_text("", encoding="utf-8")

    by_type = _call(backend, "find_files", path=str(tmp_path), type="py")
    by_query = _call(backend, "find_files", path=str(tmp_path), query="notes")
    none = _call(backend, "find_files", path=str(tmp_path), query="nothing-like-this")

    assert "src/app.py" in by_type
    assert "notes.md" not in by_type
    assert "src/notes.md" in by_query
    assert none == "No files found"


def test_grep_content_files_and_count(tmp_path: Path, monkeypatch) -> None:
    backend = _backend(tmp_path, monkeypatch)
    (tmp_path / "a.txt").write_text("Hello World\nsecond\n", encoding="utf-8")
    (tmp_path / "b.txt").write_text("nothing here\n", encoding="utf-8")

    content = _call(backend, "grep", pattern="World", path=str(tmp_path))
    insensitive = _call(
        backend, "grep", pattern="hello", path=str(tmp_path), case_insensitive=True,
    )
    files = _call(backend, "grep", pattern="World", path=str(tmp_path), output_mode="files_with_matches")
    counts = _call(backend, "grep", pattern="Hello", path=str(tmp_path), output_mode="count")
    missing = _call(backend, "grep", pattern="zzzz-not-there", path=str(tmp_path))

    assert "a.txt" in content and "Hello World" in content
    assert "a.txt" in insensitive
    assert files.strip().endswith("a.txt")
    assert "a.txt: 1" in counts
    assert "(total matches: 1 in 1 files)" in counts
    assert "No matches found" in missing
