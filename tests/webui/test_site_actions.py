from __future__ import annotations

import json

from nanobot.webui.inbound_commands import WebUICommandRouter
from nanobot.webui.site_preview import SitePreviewServer, SitePreviewSettings


class _Transport:
    def __init__(self) -> None:
        self.events: list[tuple[str, dict]] = []

    async def webui_send_event(self, connection, event: str, **payload) -> None:
        self.events.append((event, payload))

    async def webui_send_raw(self, connection, raw: str, *, label: str = "", on_sent=None) -> None:
        payload = json.loads(raw)
        self.events.append((payload.get("event", ""), payload))
        if on_sent is not None:
            on_sent()


def _router(tmp_path, connection):
    server = SitePreviewServer(SitePreviewSettings(), tmp_path / "state.json")
    router = WebUICommandRouter.__new__(WebUICommandRouter)
    router._transport = _Transport()
    router._webui_connections = {connection}
    router._site_preview = server
    return router, server


async def _open(router, connection, request_id, target):
    await router.start_webui_request(connection, {
        "request_id": request_id, "action": "site.open", "payload": {"target": target},
    })
    event, payload = router._transport.events[-1]
    assert event == "webui_response"
    assert payload["request_id"] == request_id
    return payload


async def test_open_returns_the_token_url_and_sets_the_target(tmp_path):
    router, server = _router(tmp_path, connection="conn")
    payload = await _open(router, "conn", "r1", "127.0.0.1:4317")
    assert payload["ok"] is True
    assert server.target == "http://127.0.0.1:4317"
    assert payload["result"]["target"] == "http://127.0.0.1:4317"
    assert payload["result"]["url"] == server.url()
    assert "nanobot_token=" in payload["result"]["url"]


async def test_open_rejects_a_bad_target(tmp_path):
    router, server = _router(tmp_path, connection="conn")
    payload = await _open(router, "conn", "r1", "not-a-target")
    assert payload["ok"] is False
    assert payload["error"]["status"] == 400
    assert "host:port" in payload["error"]["message"]
    assert server.target == ""


async def test_open_rejects_a_missing_target(tmp_path):
    router, _server = _router(tmp_path, connection="conn")
    await router.start_webui_request("conn", {
        "request_id": "r1", "action": "site.open", "payload": {},
    })
    _event, payload = router._transport.events[-1]
    assert payload["ok"] is False and payload["error"]["status"] == 400


async def test_close_drops_the_token_and_answers(tmp_path):
    router, server = _router(tmp_path, connection="conn")
    url = await _open(router, "conn", "r1", "127.0.0.1:4317")
    assert url["result"]["url"]
    await router.start_webui_request("conn", {
        "request_id": "r2", "action": "site.close", "payload": {},
    })
    event, payload = router._transport.events[-1]
    assert event == "webui_response"
    assert payload["request_id"] == "r2"
    assert payload["result"] == {"closed": True}
    assert server.target == ""
    assert server.url() == ""


async def test_unauthenticated_connection_cannot_open_a_site(tmp_path):
    router, server = _router(tmp_path, connection="conn")
    await router.start_webui_request("other", {
        "request_id": "r1", "action": "site.open", "payload": {"target": "127.0.0.1:4317"},
    })
    _event, payload = router._transport.events[-1]
    assert payload["error"]["status"] == 403
    assert server.target == ""


async def test_open_keeps_a_page_and_its_own_token_in_the_link(tmp_path):
    router, server = _router(tmp_path, connection="conn")
    payload = await _open(router, "conn", "r1", "http://127.0.0.1:4321/m/netfix?t=viewer")
    url = payload["result"]["url"]
    assert payload["ok"] is True
    assert url.startswith(f"{server.origin()}/m/netfix?")
    assert "t=viewer" in url
    assert server.target == "http://127.0.0.1:4321"
