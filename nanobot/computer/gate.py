"""Forced command for the daemon ssh key: sftp/scp for files, the MCP server otherwise.

``sshd`` hands the client's requested command in ``SSH_ORIGINAL_COMMAND``: an
sftp subsystem path for modern scp/sftp, ``scp -t/-f …`` for the legacy protocol.
Everything else is the MCP server, exactly as before.
"""

from __future__ import annotations

import shlex
from pathlib import Path

GATE_NAME = "ssh-gate.sh"


def gate_path(config_file: Path) -> Path:
    return Path(config_file).expanduser().resolve().parent / GATE_NAME


def render_gate(config_file: Path, python: str) -> str:
    server = f"{shlex.quote(python)} -m nanobot.computer.server --stdio --config {shlex.quote(str(config_file))}"
    return "\n".join(
        [
            "#!/bin/sh",
            "# nanobot computer gate: sftp/scp for file transfers, the MCP server otherwise.",
            'case "$SSH_ORIGINAL_COMMAND" in',
            '  */sftp-server) exec "$SSH_ORIGINAL_COMMAND" ;;',
            "  internal-sftp|sftp)",
            "    for candidate in /usr/lib/openssh/sftp-server /usr/libexec/openssh/sftp-server \\",
            "      /usr/libexec/sftp-server /usr/lib/sftp-server; do",
            '      [ -x "$candidate" ] && exec "$candidate"',
            "    done",
            "    exit 1 ;;",
            '  scp\\ *) exec /bin/sh -c "$SSH_ORIGINAL_COMMAND" ;;',
            "esac",
            f"exec {server}",
            "",
        ]
    )


def write_gate(config_file: Path, python: str) -> Path:
    path = gate_path(config_file)
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(render_gate(config_file, python), encoding="utf-8")
    path.chmod(0o700)
    return path
