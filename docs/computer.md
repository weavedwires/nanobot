# nanobot computer: connection modes

This document describes every way a bot can reach another machine ("computer"), what runs on each
side, how pairing works, and how every tool is executed.

## Glossary

- **bot** — the nanobot gateway whose agent uses the tools.
- **computer** — a machine the agent works on through `change_computer` / `tools.computers`.
- **local** — the bot's own machine; chosen with `change_computer("local")`.
- **routed tools** — `exec`, `read_file`, `write_file`, `edit_file`, `apply_patch`, `list_dir`,
  `grep`, `find_files`. They run on the active computer.
- **file tools** — `put` (bot file → computer file) and `get` (computer file → bot file). They also
  act on the active computer; with the active computer set to `local` they simply copy local files.
- **MCP** — Model Context Protocol. All four non-direct modes use an MCP server for the routed
  tools; the computer side exposes the same `ComputerTools` the agent has locally.
- **workspace** — the computer's working directory from `computer.json` (`workspace`). Relative
  paths of routed tools and file transfers resolve against it; absolute paths are used as is.
- **session state** — `change_computer` selection is per chat session; it is reset to `local` on
  conversation reset/compaction or when the computer is reported unreachable.
- **reachability** — switching to a computer runs the connection's check first; `notify_interval`
  (default 15 s) governs how often an offline computer is re-probed and announced.

## Files on disk

Bot side:

- `~/.nanobot/config.json` — `tools.computers.<name>.connection` (type, url, token, mode, host,
  user, port, identity_file, daemon, options, env, timeout, notify_interval).
- `~/.nanobot/computer/keys/<name>_ed25519` — private key created per computer
  (`--daemon` and direct ssh connect), plus `.pub`.
- `~/.ssh/authorized_keys` — in ssh listen mode holds the computer's key pinned to the bridge
  forced command.

Computer side:

- `~/.nanobot/computer.json` — token, workspace, listen address (default `0.0.0.0`), port
  (default 8380), TLS paths, ssh settings.
- `~/.nanobot/computer/keys/<hostname>_ed25519` — key created by `host init ssh connect`
  (computer dials the bot).

## Tool execution summary

- **MCP modes** (http, https, ssh listen, ssh connect daemon): every routed tool is a tool call on
  the computer's MCP server, which runs the same tool classes as the bot
  (`ExecTool`, `ReadFileTool`, `WriteFileTool`, `EditFileTool`, `ApplyPatchTool`, `ListDirTool`,
  `GrepTool`, `FindFilesTool`).
- **ssh connect direct**: no MCP server exists on the computer. `SshBackend` implements every
  routed tool on the bot over ssh:
  - `exec` — the command is the ssh remote command, run by the login shell (bash);
  - `read_file` — `cat` the file, then the local `ReadFileTool` renders the downloaded copy;
  - `write_file` — `mkdir -p` + `cat > path` with the content on stdin;
  - `edit_file` / `apply_patch` — one generated Python script is sent as
    `python3 -c '<remote_edit.py>'` with the JSON task on stdin; it applies the same matching
    rules as the local tools on the server. If `python3` is missing, the bot falls back to
    download → local edit → upload;
  - `list_dir` — `find` with prune of common noise directories (`.git`, `node_modules`, …);
  - `find_files` — `find` output filtered by query/glob/type/sort/limit on the bot;
  - `grep` — `grep -R` with `--exclude-dir`, `-i`, `-F/-E`, context and `-l`/`-c` modes.
- **put / get** never use base64; files are streamed as raw bytes through the transport:
  - http/https — HTTP `POST`/`GET` on `/files/<path>` with `Authorization: Bearer <token>`;
  - ssh connect direct — `scp` (sftp protocol; legacy `-O` fallback) on a new ssh connection with
    the computer's key;
  - ssh connect daemon — the computer's loopback file gateway, reached through an
    `ssh -N -L 127.0.0.1:<local>:127.0.0.1:<port>` tunnel opened by the bot;
  - ssh listen — the same file gateway on the computer, reached through the `ssh -R` tunnel
    described below.

## Running the computer side (`host setup`)

- Linux: `nanobot computer host setup` writes and starts the systemd user unit
  `nanobot-computer.service` (`~/.config/systemd/user/`); `--dry-run` prints it, `--no-start` skips
  the start.
- Windows: there is no systemd. `host setup` registers the tray supervisor in
  `HKCU\Software\Microsoft\Windows\CurrentVersion\Run` as
  `"<pythonw>" -m nanobot.computer.tray --config "<config>" --name nanobot-computer` — logon
  autostart without a console window and without admin rights — and starts it detached unless
  `--no-start`. The tray app owns the server: it starts `python -m nanobot.computer.server`,
  appends its output to `~/.nanobot/logs/nanobot-computer.log`, restarts it 5 s after exit,
  writes its state to `~/.nanobot/run/nanobot-computer.json` and shows a notification-area icon
  (status, Restart, Open log, Quit). `host control status` reads that state file, `start` and
  `restart` launch the tray, `stop` sends it `WM_CLOSE` so it stops the server too. Older
  `.vbs`/`.cmd`/Startup entries are removed on setup; `host uninstall` removes the tray autostart.
  A real Windows service is not used: it needs admin rights and runs as LocalSystem/another
  account, not as the logged-in user whose workspace, keys and ssh config the computer side works
  with.

## 1. HTTP

Roles: the computer runs a nanobot HTTP daemon; the bot is an HTTP client.

Computer setup:

- `nanobot computer host init http [PORT]` writes `~/.nanobot/computer.json` with a fresh bearer
  token (`secrets.token_urlsafe(32)`), workspace, `listen = 0.0.0.0` (default) and `port = 8380`.
- `nanobot computer host setup` installs and starts the user unit `nanobot-computer.service`:
  `python -m nanobot.computer.server --config ~/.nanobot/computer.json`.
- The init prints one ready command per assigned external address (from `ip -o addr show scope
  global`, skipping loopback, link-local and container bridges such as `docker0`, `br-*`, `veth*`,
  `virbr*`; IPv6 addresses are bracketed):
  `nanobot computer client add http <name> <scheme>://<address>:<port> <token>`.

Bot setup:

- `nanobot computer client add http <name> <url> <token>` saves type `http`/`https`, url and token.
- No ssh key and no `authorized_keys` changes.

Server surface (all but `/healthz` require `Authorization: Bearer <token>`, compared in constant
time):

- `GET /healthz` — unauthenticated liveness probe used by `change_computer`.
- `/mcp` — streamable HTTP MCP transport (routed tools).
- `/sse` + `/messages/` — SSE MCP transport.
- `GET /files/<path>` — raw file download; `POST /files/<path>` — replace file with the raw
  request body (parents created, returns JSON `{path, bytes}`); 404 if missing on GET.

Notes:

- `http` sends the token and file bytes in clear text; use `https` or a trusted tunnel when the
  network is not trusted.
- Relative paths resolve against the computer's workspace; absolute paths (including
  `/files//absolute/path` URLs) work without restrictions.

## 2. HTTPS

Same as HTTP with TLS on the computer side.

- `nanobot computer host init https <PORT> --certfile <pem> --keyfile <pem>` writes the same
  config with `connection.type = "https"` and TLS paths enabled; init prints the ready
  `client add http` command with an `https://` URL.
- Bot connection type becomes `https` and the URL must start with `https://`.
- Uvicorn serves TLS with the given certificate; everything else (token auth, routes, file
  streaming, MCP) is identical to HTTP.

## 3. ssh connect, direct (no daemon)

Roles: the bot dials the computer's sshd; **nothing of nanobot runs on the computer**. Only sshd,
a login shell (bash) and standard POSIX tools (`cat`, `find`, `grep`, `mkdir`, …) are needed;
`python3` is optional (edit/apply_patch run remotely when present, otherwise the fallback path
downloads the file).

Pairing:

- Bot: `nanobot computer client add ssh connect <name> [user@]host[:port]` (default mode, no
  `--daemon`). Creates a dedicated key `~/.nanobot/computer/keys/<name>_ed25519`, stores
  `type=ssh, mode=connect, host, user, port, identity_file`, prints the public key and a
  copy-pasteable shell command that appends it to the server user's `~/.ssh/authorized_keys`
  idempotently (`mkdir -p ~/.ssh && chmod 700`, `grep -qxF` guard, `printf >>`, `chmod 600`).
- Computer: run that command as the ssh user, or (if the nanobot CLI is installed there)
  `nanobot computer host init ssh key '<public key>'` which just appends the key. A plain login key
  is used: no `command=` forced command.
- If the server is an ssh config alias, the target can be just the alias.

Check and transport:

- `check` runs `ssh … 'printf ok'` and expects `ok`.
- Every routed tool is a separate ssh connection whose remote command is a short shell script
  (`ssh … '<script>'`), executed by the login shell.
- `put`/`get` use `scp` with the same key and options (`-i`, `-o`, `-P`), fresh connections.

## 4. ssh connect, daemon

Roles: the bot dials the computer's sshd; the key's forced command runs the nanobot MCP server on
the computer; nanobot must be installed there (Python environment + config at the default
`~/.nanobot/computer.json`).

Pairing:

- Computer: `nanobot computer host init ssh listener ['<bot public key>']` writes
  `~/.nanobot/computer.json` (`connection.type = ssh`, `ssh.mode = listen`, workspace) and pins
  the bot's key to the MCP server:

  `command="<python> -m nanobot.computer.server --stdio --config <config>",no-pty,permitopen="127.0.0.1:*",no-agent-forwarding,no-X11-forwarding ssh-ed25519 …`

- Bot: `nanobot computer client add ssh connect <name> <user@host[:port]> --daemon` creates the
  dedicated key and stores `daemon: true`; prints `nanobot computer host init ssh listener
  '<public key>'` to run on the computer side.

Transport:

- The bot opens `ssh … <target>` with no remote command; the key's forced command starts the
  computer's MCP server over stdin/stdout (`python -m nanobot.computer.server --stdio`).
- `check` initializes an MCP session and lists its tools.
- Routed tools are MCP calls; the computer's workspace from `computer.json` applies.
- **File transfers** use the same loopback HTTP file gateway as ssh listen: the computer's stdio
  server starts a file server on `127.0.0.1:<random port>` with an ephemeral bearer token and
  reports `{port, token}` through the MCP tool `files_info`. The bot opens a second ssh connection
  with `-N -L 127.0.0.1:<local port>:127.0.0.1:<port>` (allowed by `permitopen="127.0.0.1:*"`),
  picks a free local port itself (OpenSSH does not allocate port 0 for `-L`) and streams
  `POST`/`GET /files/<path>` with the bearer token through that tunnel.
- `put`/`get` do **not** use scp here; `scp`/sftp is reserved for the direct mode.

## 5. ssh listen (computer dials the bot)

Roles: the computer is behind NAT and opens the ssh connection to the bot; the **bot** keeps the
sshd and pins a forced command on the computer's key.

Pairing:

- Computer: `nanobot computer host init ssh connect <user@bot-host[:port]>` creates
  `~/.nanobot/computer/keys/<hostname>_ed25519`, writes `computer.json` with
  `ssh.mode = connect` and `identity_file`, and prints its public key plus the command for the
  bot.
- Bot: `nanobot computer client add ssh listen <name> ['<computer public key>']` registers the
  machine (`type=ssh, mode=listen`) and appends to the bot's `~/.ssh/authorized_keys`:

  `command="<nanobot> computer host bridge --identity <name>",no-pty,permitlisten="127.0.0.1:*",no-agent-forwarding,no-X11-forwarding ssh-ed25519 …`

  The `command=` is the bridge for exactly this computer; `permitlisten` restricts remote port
  forwarding to loopback (needed by the file gateway).

Runtime:

- The computer runs `python -m nanobot.computer.server --config ~/.nanobot/computer.json`
  (e.g. `host setup` + `host control start`); the process dials the bot with
  `ssh -T -o BatchMode=yes -o ServerAliveInterval=15 -o StrictHostKeyChecking=accept-new
  -o ExitOnForwardFailure=yes -R 127.0.0.1:0:127.0.0.1:<file-port> <user>@<bot>`, reconnecting
  after a 5 s pause if the channel drops.
- On the bot, sshd runs the forced `bridge` command for that key; it exposes the ssh channel on a
  per-computer unix socket `<runtime-dir>/nanobot-computer/<name>.sock`, and the bot's MCP client
  runs `nanobot computer host attach --identity <name>` to attach to it.
- The computer's local MCP server (its `ComputerTools`, with its workspace) serves the routed
  tools over that channel.

File transfers (`put`/`get`):

- The computer starts a loopback HTTP file server on `127.0.0.1:<random port>` with an ephemeral
  bearer token and requests `-R 127.0.0.1:0:127.0.0.1:<file-port>`.
- sshd on the bot allocates a port on the bot's loopback; ssh reports it (`Allocated port N for
  remote forward to …`), the computer parses this line and serves it, together with the token, as
  the MCP tool `files_info`.
- The bot streams raw bytes over `http://127.0.0.1:<port>/files/<path>` (`POST`/`GET`, Bearer
  token) through the tunnel. No base64.

Notes:

- Both sides need the same `nanobot` version; the computer needs outbound ssh to the bot.
- One socket per computer name; multiple computers can dial the same bot simultaneously.
- `change_computer` checks reachability through the existing attach session.
