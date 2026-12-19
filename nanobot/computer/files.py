"""Raw file streaming shared by the http server and the reverse ssh file gateway."""

from __future__ import annotations

import secrets
from dataclasses import dataclass
from pathlib import Path

from starlette.applications import Starlette
from starlette.requests import Request
from starlette.responses import FileResponse, JSONResponse, Response
from starlette.routing import Route
from starlette.types import ASGIApp, Receive, Scope, Send

FILES_PATH = "/files/{path:path}"
FILES_URL = "/files/"


class BearerAuth:
    """Reject any request without the configured bearer token."""

    def __init__(self, app: ASGIApp, token: str, *, public: tuple[str, ...] = ()) -> None:
        self._app = app
        self._expected = f"Bearer {token}".encode("latin-1")
        self._public = frozenset(public)

    async def __call__(self, scope: Scope, receive: Receive, send: Send) -> None:
        if scope["type"] == "http" and scope["path"] not in self._public:
            headers = dict(scope.get("headers") or [])
            provided = headers.get(b"authorization", b"")
            if not secrets.compare_digest(provided, self._expected):
                await JSONResponse({"error": "unauthorized"}, status_code=401)(scope, receive, send)
                return
        await self._app(scope, receive, send)


@dataclass
class FilesTunnel:
    """How the bot reaches a reverse-dialed computer's file server through ssh."""

    token: str
    remote_port: int | None = None


class FileStore:
    """GET downloads a file, POST replaces it with the raw request body."""

    def __init__(self, workspace: Path) -> None:
        self._workspace = Path(workspace).expanduser().resolve()

    @property
    def workspace(self) -> Path:
        return self._workspace

    def resolve(self, path: str) -> Path:
        candidate = Path(path).expanduser()
        return candidate if candidate.is_absolute() else self._workspace / candidate

    async def handle(self, request: Request) -> Response:
        target = self.resolve(request.path_params["path"])
        if request.method == "POST":
            return await self._write(request, target)
        return await self._read(target)

    async def _read(self, target: Path) -> Response:
        if not target.is_file():
            return JSONResponse({"error": f"not a file: {target}"}, status_code=404)
        return FileResponse(target, media_type="application/octet-stream")

    async def _write(self, request: Request, target: Path) -> Response:
        if target.is_dir():
            return JSONResponse({"error": f"is a directory: {target}"}, status_code=400)
        target.parent.mkdir(parents=True, exist_ok=True)
        size = 0
        with target.open("wb") as handle:
            async for chunk in request.stream():
                if chunk:
                    handle.write(chunk)
                    size += len(chunk)
        return JSONResponse({"path": str(target), "bytes": size})


def build_files_app(store: FileStore, token: str) -> ASGIApp:
    """A loopback-only file server guarded by its own bearer token."""
    routes = [Route(FILES_PATH, store.handle, methods=["GET", "POST"])]
    return BearerAuth(Starlette(routes=routes), token)
