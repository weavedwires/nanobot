"""Computer tools over plain ssh: no nanobot process runs on the managed machine.

Every routed tool is rewritten as a short shell script, a `cat`/stdin transfer, or a
local reuse of the same tool over a downloaded temporary copy (read_file, edit_file,
apply_patch), so the remote side needs only sshd and standard POSIX utilities.
"""

from __future__ import annotations

import asyncio
import contextlib
import fnmatch
import json
import re
import shlex
import shutil
import subprocess
import sys
import tempfile
import time
from functools import lru_cache
from pathlib import Path
from typing import Any

from nanobot.config.schema import ComputerConnectionConfig

IGNORE_DIRS = (
    ".git", "node_modules", "__pycache__", ".venv", "venv",
    "dist", "build", ".tox", ".mypy_cache", ".pytest_cache",
    ".ruff_cache", ".coverage", "htmlcov",
)

TYPE_GLOBS: dict[str, tuple[str, ...]] = {
    "py": ("*.py", "*.pyi"),
    "python": ("*.py", "*.pyi"),
    "js": ("*.js", "*.jsx", "*.mjs", "*.cjs"),
    "ts": ("*.ts", "*.tsx", "*.mts", "*.cts"),
    "tsx": ("*.tsx",),
    "jsx": ("*.jsx",),
    "json": ("*.json",),
    "md": ("*.md", "*.mdx"),
    "markdown": ("*.md", "*.mdx"),
    "go": ("*.go",),
    "rs": ("*.rs",),
    "rust": ("*.rs",),
    "java": ("*.java",),
    "sh": ("*.sh", "*.bash"),
    "yaml": ("*.yaml", "*.yml"),
    "yml": ("*.yaml", "*.yml"),
    "toml": ("*.toml",),
    "sql": ("*.sql",),
    "html": ("*.html", "*.htm"),
    "css": ("*.css", "*.scss", "*.sass"),
}

DEFAULT_READ_LIMIT = 2000
MAX_OUTPUT_CHARS = 40_000


class SshError(RuntimeError):
    """A remote command failed or timed out."""


def _q(value: str) -> str:
    return shlex.quote(value)


def _decode(data: bytes) -> str:
    return data.decode("utf-8", errors="replace")


@lru_cache(maxsize=1)
def _remote_edit_source() -> str:
    return Path(__file__).with_name("remote_edit.py").read_text(encoding="utf-8")


def _glob_variants(pattern: str) -> list[str]:
    pending = [pattern.replace("\\", "/")]
    out: list[str] = []
    while pending:
        current = pending.pop()
        match = re.search(r"\{([^{}]*)\}", current)
        if match is None:
            out.append(current)
            continue
        options = match.group(1).split(",")
        pending.extend(current[: match.start()] + part + current[match.end():] for part in options)
    return out


def _match_glob(rel_path: str, name: str, pattern: str) -> bool:
    for variant in _glob_variants(pattern):
        if "/" not in variant:
            if fnmatch.fnmatch(name, variant):
                return True
        elif fnmatch.fnmatch(rel_path, variant) or fnmatch.fnmatch(rel_path, variant.lstrip("./")):
            return True
    return False


def _type_globs(file_type: str | None) -> tuple[str, ...]:
    if not file_type:
        return ()
    return TYPE_GLOBS.get(file_type.lower(), (f"*.{file_type.lower()}",))


def _paginate(items: list[str], limit: int | None, offset: int) -> tuple[list[str], bool]:
    if limit is None:
        return items[offset:], False
    end = offset + limit
    return items[offset:end], len(items) > end


class SshBackend:
    """Implements the routed computer tools directly over an ssh login."""

    def __init__(self, name: str, connection: ComputerConnectionConfig) -> None:
        self.name = name
        self.connection = connection

    # -- transport ---------------------------------------------------------

    def ssh_base(self) -> list[str]:
        conn = self.connection
        binary = shutil.which("ssh") or "ssh"
        parts = [
            binary,
            "-T",
            "-o", "BatchMode=yes",
            "-o", "ServerAliveInterval=15",
            "-o", "ServerAliveCountMax=3",
            "-o", "StrictHostKeyChecking=accept-new",
        ]
        if conn.identity_file:
            parts += ["-i", conn.identity_file]
        for option in conn.options:
            parts += ["-o", option]
        if conn.port:
            parts += ["-p", str(conn.port)]
        target = f"{conn.user}@{conn.host}" if conn.user else conn.host
        return [*parts, target]

    async def _run(
        self, script: str, *, stdin: bytes = b"", timeout: float = 120.0
    ) -> tuple[int, bytes, bytes]:
        # The script is the remote command string itself: sshd hands it to the login
        # shell (bash on practically every server), not to a forced sh.
        argv = [*self.ssh_base(), script]
        creationflags = getattr(subprocess, "CREATE_NO_WINDOW", 0) if sys.platform == "win32" else 0
        process = await asyncio.create_subprocess_exec(
            *argv,
            stdin=asyncio.subprocess.PIPE,
            stdout=asyncio.subprocess.PIPE,
            stderr=asyncio.subprocess.PIPE,
            creationflags=creationflags,
        )
        try:
            out, err = await asyncio.wait_for(process.communicate(stdin), timeout)
        except asyncio.TimeoutError:
            with contextlib.suppress(ProcessLookupError):
                process.kill()
            with contextlib.suppress(Exception):
                await process.wait()
            raise SshError(f"ssh command timed out after {timeout:g}s") from None
        return int(process.returncode or 0), out, err

    async def check(self) -> None:
        code, out, err = await self._run("printf ok", timeout=15.0)
        if code != 0 or out.strip() != b"ok":
            raise SshError(_decode(err).strip() or f"ssh exited with {code}")

    async def _download(self, path: str) -> tuple[int, bytes, str]:
        code, out, err = await self._run(f"cat -- {_q(path)}", timeout=300.0)
        return code, out, _decode(err).strip()

    async def _upload(self, path: str, data: bytes) -> tuple[int, str]:
        parent = str(Path(path).parent)
        script = f"mkdir -p -- {_q(parent)} && cat > {_q(path)}"
        code, _out, err = await self._run(script, stdin=data, timeout=300.0)
        return code, _decode(err).strip()

    # -- dispatch -----------------------------------------------------------

    async def call(self, tool: str, arguments: dict[str, Any]) -> str:
        handler = getattr(self, f"_tool_{tool}", None)
        if handler is None:
            return f"Error: unknown tool: {tool}"
        return str(await handler(arguments))

    async def _tool_exec(self, arguments: dict[str, Any]) -> str:
        command = arguments.get("command") or arguments.get("cmd")
        if not command:
            return "Error: Missing command. Provide command or cmd."
        script = shlex.join(str(part) for part in command) if isinstance(command, list) else str(command)
        workdir = arguments.get("workdir") or arguments.get("working_dir")
        if workdir:
            script = f"cd {_q(str(workdir))} && {script}"
        raw_timeout = arguments.get("timeout") or arguments.get("max_runtime")
        timeout = float(raw_timeout) if raw_timeout else 3600.0
        started = time.monotonic()
        try:
            code, out, err = await self._run(script, timeout=timeout)
        except SshError as exc:
            return f"Error executing command: {exc}"
        elapsed = time.monotonic() - started
        text = _decode(out) + _decode(err)
        max_chars = arguments.get("max_output_chars") or arguments.get("max_output_tokens")
        if isinstance(max_chars, int) and max_chars > 0 and len(text) > max_chars:
            skipped = len(text) - max_chars
            text = text[:max_chars] + f"\n({skipped:,} chars truncated from output)\n"
        parts = [text.rstrip("\n")] if text.strip() else []
        parts.append(f"Exit code: {code}")
        parts.append(f"Elapsed: {elapsed:.1f}s")
        return "\n".join(parts)

    async def _tool_read_file(self, arguments: dict[str, Any]) -> str:
        path = arguments.get("path")
        if not path:
            return "Error reading file: Unknown path"
        code, data, error = await self._download(str(path))
        if code != 0:
            if "No such file" in error or "cannot open" in error.lower():
                return f"Error: File not found: {path}"
            return f"Error reading file: {error}"

        from nanobot.agent.tools.filesystem import ReadFileTool

        with tempfile.TemporaryDirectory(prefix="nanobot-ssh-read-") as tmp:
            local = Path(tmp) / f"file{Path(str(path)).suffix}"
            local.write_bytes(data)
            tool = ReadFileTool(workspace=Path(tmp))
            result = await tool.execute(
                path=str(local),
                offset=arguments.get("offset", 1) or 1,
                limit=arguments.get("limit"),
                pages=arguments.get("pages"),
                force=bool(arguments.get("force", False)),
            )
            return _format_tool_result(result).replace(str(local), str(path))

    async def _tool_write_file(self, arguments: dict[str, Any]) -> str:
        path = arguments.get("path")
        content = arguments.get("content")
        if not path:
            return "Error writing file: Unknown path"
        if content is None:
            return "Error writing file: Unknown content"
        code, error = await self._upload(str(path), str(content).encode("utf-8"))
        if code != 0:
            return f"Error writing file: {error or f'ssh exited with {code}'}"
        return f"Successfully wrote {len(str(content))} characters to {path}"

    async def _remote_edit(self, tool: str, arguments: dict[str, Any]) -> tuple[bool, str]:
        """Run an edit task as a generated python3 script on the remote; False if no python3."""
        task = json.dumps({"tool": tool, "arguments": arguments}, ensure_ascii=False)
        command = f"python3 -c {shlex.quote(_remote_edit_source())}"
        code, out, err = await self._run(
            command,
            stdin=task.encode("utf-8"),
            timeout=120.0,
        )
        if code == 127:
            return False, ""
        text = _decode(out).strip()
        if not text:
            text = _decode(err).strip() or f"Error: remote edit script failed (exit {code})"
        return True, text

    async def _tool_edit_file(self, arguments: dict[str, Any]) -> str:
        handled, text = await self._remote_edit("edit_file", dict(arguments))
        if handled:
            return text
        from nanobot.agent.tools.filesystem import EditFileTool

        path = arguments.get("path")
        if not path:
            return "Error: Unknown path"
        code, data, error = await self._download(str(path))
        if code != 0:
            if "No such file" in error.lower():
                return f"Error: File not found: {path}"
            return f"Error: {error}"

        params = {key: value for key, value in arguments.items() if key != "path"}
        with tempfile.TemporaryDirectory(prefix="nanobot-ssh-edit-") as tmp:
            local = Path(tmp) / f"file{Path(str(path)).suffix}"
            local.write_bytes(data)
            tool = EditFileTool(workspace=Path(tmp))
            result = await tool.execute(path=str(local), **params)
            text = _format_tool_result(result)
            if _is_error_result(result):
                return text
            uploaded, upload_error = await self._upload(str(path), local.read_bytes())
            if uploaded != 0:
                return f"Error writing file: {upload_error or f'ssh exited with {uploaded}'}"
            return text.replace(str(local), str(path))

    async def _tool_apply_patch(self, arguments: dict[str, Any]) -> str:
        handled, text = await self._remote_edit("apply_patch", dict(arguments))
        if handled:
            return text
        from nanobot.agent.tools.apply_patch import ApplyPatchTool

        edits = arguments.get("edits")
        dry_run = bool(arguments.get("dry_run", False))
        if not isinstance(edits, list) or not edits:
            return "Error: patch must provide edits"
        remote_paths: list[str] = []
        for edit in edits:
            if isinstance(edit, dict) and isinstance(edit.get("path"), str):
                value = edit["path"]
                if value and value not in remote_paths:
                    remote_paths.append(value)

        with tempfile.TemporaryDirectory(prefix="nanobot-ssh-patch-") as tmp:
            root = Path(tmp)
            mapping: dict[str, str] = {}
            for remote in remote_paths:
                rel = remote.lstrip("/") if remote.startswith("/") else remote
                rel = str(Path(rel))
                mapping[remote] = rel
                code, data, _error = await self._download(remote)
                target = root / rel
                if code == 0:
                    target.parent.mkdir(parents=True, exist_ok=True)
                    target.write_bytes(data)
            rewritten = []
            for edit in edits:
                if isinstance(edit, dict) and isinstance(edit.get("path"), str) and edit["path"] in mapping:
                    copy = dict(edit)
                    copy["path"] = mapping[edit["path"]]
                    rewritten.append(copy)
                else:
                    rewritten.append(edit)
            tool = ApplyPatchTool(workspace=root)
            result = await tool.execute(edits=rewritten, dry_run=dry_run)
            text = _format_tool_result(result)
            if _is_error_result(result):
                return text
            if not dry_run:
                for remote in remote_paths:
                    local = root / mapping[remote]
                    if local.is_file():
                        code, error = await self._upload(remote, local.read_bytes())
                        if code != 0:
                            return f"Error writing file {remote}: {error or f'ssh exited with {code}'}"
            for remote in sorted(remote_paths, key=len, reverse=True):
                text = text.replace(mapping[remote], remote)
            return text

    async def _tool_list_dir(self, arguments: dict[str, Any]) -> str:
        path = arguments.get("path")
        if path is None:
            return "Error listing directory: Unknown path"
        path = str(path)
        recursive = bool(arguments.get("recursive", False))
        cap = int(arguments.get("max_entries") or 200)
        prunes = " -o ".join(f"-name {_q(name)}" for name in IGNORE_DIRS)
        guard = (
            f"if [ ! -e {_q(path)} ]; then echo missing >&2; exit 44; fi; "
            f"if [ ! -d {_q(path)} ]; then echo notdir >&2; exit 45; fi; "
        )
        if recursive:
            script = guard + (
                f"find {_q(path)} -mindepth 1 \\( -type d \\( {prunes} \\) -prune \\) "
                "-o -printf '%y\\t%P\\n'"
            )
        else:
            script = guard + f"find {_q(path)} -mindepth 1 -maxdepth 1 -printf '%y\\t%f\\n'"
        code, out, err = await self._run(script, timeout=120.0)
        if code == 44:
            return f"Error: Directory not found: {path}"
        if code == 45:
            return f"Error: Not a directory: {path}"
        if code != 0:
            return f"Error listing directory: {_decode(err).strip()}"

        entries: list[tuple[str, bool]] = []
        for line in _decode(out).splitlines():
            if "\t" not in line:
                continue
            kind, name = line.split("\t", 1)
            if not name:
                continue
            parts = name.split("/")
            if any(part in IGNORE_DIRS for part in parts[:-1]):
                continue
            if len(parts) == 1 and parts[0] in IGNORE_DIRS:
                continue
            is_dir = kind == "d"
            entries.append((name, is_dir))
        entries.sort(key=lambda item: item[0])
        total = len(entries)
        shown = entries[:cap]
        if recursive:
            items = [f"{name}/" if is_dir else name for name, is_dir in shown]
        else:
            items = [f"{'📁' if is_dir else '📄'} {name}" for name, is_dir in shown]
        if not items:
            return f"Directory {path} is empty"
        result = "\n".join(items)
        if total > cap:
            result += f"\n\n(truncated, showing first {cap} of {total} entries)"
        return result

    async def _tool_find_files(self, arguments: dict[str, Any]) -> str:
        path = str(arguments.get("path") or ".")
        query = arguments.get("query")
        glob = arguments.get("glob")
        file_type = arguments.get("type")
        include_dirs = bool(arguments.get("include_dirs", False))
        sort = arguments.get("sort") or "path"
        if sort not in {"path", "modified"}:
            return "Error: sort must be 'path' or 'modified'"
        head_limit = arguments.get("head_limit")
        limit = 200 if head_limit is None else (None if int(head_limit) == 0 else int(head_limit))
        offset = int(arguments.get("offset") or 0)
        if glob:
            try:
                _glob_variants(glob)
            except Exception as exc:  # noqa: BLE001
                return f"Error: Invalid glob: {exc}"

        prunes = " -o ".join(f"-name {_q(name)}" for name in IGNORE_DIRS)
        script = (
            f"if [ -f {_q(path)} ]; then printf 'f\\t0\\t%s\\n' \"$(basename -- {_q(path)})\"; "
            f"elif [ -d {_q(path)} ]; then find {_q(path)} -mindepth 1 "
            f"\\( -type d \\( {prunes} \\) -prune \\) -o -printf '%y\\t%T@\\t%P\\n'; "
            "else echo missing >&2; exit 1; fi"
        )
        code, out, err = await self._run(script, timeout=120.0)
        if code == 1:
            return f"Error: Path not found: {path}"
        if code != 0:
            return f"Error finding files: {_decode(err).strip()}"

        globs = _type_globs(file_type)
        terms = query.lower().split() if query else []
        found: list[tuple[str, float, bool]] = []
        for line in _decode(out).splitlines():
            pieces = line.split("\t")
            if len(pieces) < 3:
                continue
            kind, raw_mtime, rel = pieces[0], pieces[1], pieces[2]
            if not rel:
                continue
            is_dir = kind == "d"
            name = rel.rsplit("/", 1)[-1]
            if is_dir and not include_dirs:
                continue
            if glob and not _match_glob(rel, name, glob):
                continue
            if globs and (is_dir or not any(fnmatch.fnmatch(name, pattern) for pattern in globs)):
                continue
            if terms and not all(term in rel.lower() for term in terms):
                continue
            try:
                mtime = float(raw_mtime)
            except ValueError:
                mtime = 0.0
            found.append((rel, mtime, is_dir))

        if sort == "modified":
            found.sort(key=lambda item: (-item[1], item[0]))
        else:
            found.sort(key=lambda item: item[0])
        displayed = [f"{rel}/" if is_dir else rel for rel, _mtime, is_dir in found]
        page, truncated = _paginate(displayed, limit, offset)
        if not page:
            return "No files found"
        result = "\n".join(page)
        if truncated:
            result += f"\n\n(pagination: limit={limit}, offset={offset})"
        elif offset > 0:
            result += f"\n\n(pagination: offset={offset})"
        return result

    async def _tool_grep(self, arguments: dict[str, Any]) -> str:
        pattern = arguments.get("pattern")
        if pattern is None:
            return "Error searching files: missing pattern"
        pattern = str(pattern)
        path = str(arguments.get("path") or ".")
        glob = arguments.get("glob")
        file_type = arguments.get("type")
        case_insensitive = bool(arguments.get("case_insensitive", False))
        fixed_strings = bool(arguments.get("fixed_strings", False))
        output_mode = arguments.get("output_mode") or "content"
        before = int(arguments.get("context_before") or 0)
        after = int(arguments.get("context_after") or 0)
        head_limit = arguments.get("head_limit")
        offset = int(arguments.get("offset") or 0)
        limit = 250 if head_limit is None else (None if int(head_limit) == 0 else int(head_limit))

        cmd = ["grep", "-R", "-I", "-H"]
        if output_mode == "content":
            cmd.append("-n")
        elif output_mode == "files_with_matches":
            cmd.append("-l")
        elif output_mode == "count":
            cmd.append("-c")
        else:
            return f"Error searching files: unknown output_mode {output_mode!r}"
        for name in IGNORE_DIRS:
            cmd.append(f"--exclude-dir={name}")
        globs: tuple[str, ...] = _type_globs(file_type)
        simple_globs: tuple[str, ...] = tuple(g for g in globs if "/" not in g)
        for item in simple_globs:
            cmd.append(f"--include={item}")
        if case_insensitive:
            cmd.append("-i")
        cmd.append("-F" if fixed_strings else "-E")
        if output_mode == "content":
            if before > 0:
                cmd += ["-B", str(before)]
            if after > 0:
                cmd += ["-A", str(after)]
        cmd += ["-e", pattern, "--", path]
        script = " ".join(_q(part) for part in cmd)
        code, out, err = await self._run(script, timeout=120.0)
        text = _decode(out)
        if code == 2:
            return f"Error searching files: {_decode(err).strip()}"
        if code == 1 or not text.strip():
            return f"No matches found for pattern '{pattern}' in {path}"

        def rel_of(raw: str) -> str:
            value = raw
            if path not in {".", "./"}:
                prefix = path.rstrip("/") + "/"
                if value.startswith(prefix):
                    value = value[len(prefix):]
            if value.startswith("./"):
                value = value[2:]
            return value

        lines = text.splitlines()
        if output_mode == "content":
            def keep(line: str) -> bool:
                if line == "--":
                    return True
                if ":" not in line:
                    return True
                candidate = line.split(":", 1)[0]
                if glob and not _match_glob(rel_of(candidate), Path(candidate).name, glob):
                    return False
                if globs and not any(fnmatch.fnmatch(Path(candidate).name, g) for g in globs):
                    return False
                return True

            lines = [line for line in lines if keep(line)]
            page, truncated = _paginate(lines, limit, offset)
            if not page:
                return f"No matches found for pattern '{pattern}' in {path}"
            result = "\n".join(page)
            if len(result) > MAX_OUTPUT_CHARS:
                result = result[:MAX_OUTPUT_CHARS] + f"\n({len(result) - MAX_OUTPUT_CHARS:,} chars truncated from output)"
            if truncated:
                result += f"\n\n(pagination: limit={limit}, offset={offset})"
            return result

        if output_mode == "count":
            entries: list[str] = []
            total = 0
            for line in lines:
                raw_path, _, raw_count = line.rpartition(":")
                if not raw_count.isdigit():
                    continue
                count = int(raw_count)
                if count <= 0:
                    continue
                if glob and not _match_glob(rel_of(raw_path), Path(raw_path).name, glob):
                    continue
                if globs and not any(fnmatch.fnmatch(Path(raw_path).name, g) for g in globs):
                    continue
                total += count
                entries.append(f"{raw_path}: {count}")
            if not entries:
                return f"No matches found for pattern '{pattern}' in {path}"
            page, truncated = _paginate(entries, limit, offset)
            result = "\n".join(page) + f"\n\n(total matches: {total} in {len(entries)} files)"
            if truncated:
                result += f"\n(pagination: limit={limit}, offset={offset})"
            return result

        paths = [line for line in lines if line.strip()]
        filtered = [
            p for p in paths
            if (not glob or _match_glob(rel_of(p), Path(p).name, glob))
            and (not globs or any(fnmatch.fnmatch(Path(p).name, g) for g in globs))
        ]
        page, truncated = _paginate(filtered, limit, offset)
        if not page:
            return f"No matches found for pattern '{pattern}' in {path}"
        result = "\n".join(page)
        if truncated:
            result += f"\n\n(pagination: limit={limit}, offset={offset})"
        return result


def _format_tool_result(result: Any) -> str:
    return str(result)


def _is_error_result(result: Any) -> bool:
    return bool(getattr(result, "is_error", False))
