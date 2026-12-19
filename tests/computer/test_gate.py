from __future__ import annotations

from pathlib import Path

from nanobot.computer.gate import gate_path, render_gate, write_gate


def test_gate_dispatches_sftp_scp_and_the_mcp_server(tmp_path: Path) -> None:
    config = tmp_path / "computer.json"

    script = render_gate(config, "/opt/venv/bin/python")

    assert "*/sftp-server" in script
    assert "scp\\ *" in script
    assert "exec /opt/venv/bin/python -m nanobot.computer.server --stdio --config" in script
    assert str(config) in script


def test_write_gate_creates_an_executable_next_to_the_config(tmp_path: Path) -> None:
    config = tmp_path / "computer.json"

    path = write_gate(config, "/opt/venv/bin/python")

    assert path == gate_path(config)
    assert path.is_file()
    assert path.stat().st_mode & 0o111
    assert path.read_text(encoding="utf-8").startswith("#!/bin/sh")
