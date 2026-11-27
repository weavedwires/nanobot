from __future__ import annotations

import pytest

from nanobot.agent.site_links import parse_site_media, site_markdown, split_site_media

URL = "https://s.d.agent.wwire.su/?t=abc_DEF-123"


@pytest.mark.parametrize("entry", [
    f"site:{URL}",
    f"SITE:{URL}",
    f"site://{URL}",
    f'site:"{URL}"',
    f"site:'{URL}'",
    f"site:`{URL}`",
    f"site:«{URL}»",
    f"  site:{URL}  ",
    f"site:{URL}.",
    f"site:{URL});",
    f"site:<{URL}>",
    f"site://s.d.agent.wwire.su/?t=abc_DEF-123",
])
def test_site_entries_survive_any_wrapping(entry):
    assert parse_site_media(entry) == URL


@pytest.mark.parametrize("entry", [
    "https://s.d.agent.wwire.su/?t=abc",
    "/tmp/chart.png",
    "site:",
    "site:not-a-url",
    "site:ftp://example.com/x",
    "",
    None,
    42,
])
def test_non_site_entries_stay_files(entry):
    assert parse_site_media(entry) is None


def test_split_keeps_files_in_order_and_hands_sites_over():
    sites, files = split_site_media([
        "site:" + URL, "/tmp/a.png", ' site:"https://s.d.agent.wwire.su/?t=second" ', "notes.pdf",
    ])
    assert sites == [URL, "https://s.d.agent.wwire.su/?t=second"]
    assert files == ["/tmp/a.png", "notes.pdf"]


def test_markdown_carries_one_embed_per_site():
    assert site_markdown([URL]) == f"[Сайт](site:{URL})"


async def test_message_tool_turns_a_site_entry_into_an_embed(tmp_path):
    from nanobot.agent.tools.message import MessageTool

    sent = []

    async def send(message):
        sent.append(message)

    tool = MessageTool(send_callback=send, default_channel="websocket", default_chat_id="chat-1",
                       workspace=tmp_path, restrict_to_workspace=False)
    result = await tool.execute(content="Смотри сюда", media=[f'site:"{URL}"', str(tmp_path / "note.txt")])

    assert "ok" in result.lower() or "sent" in result.lower()
    assert len(sent) == 1
    message = sent[0]
    assert f"[Сайт](site:{URL})" in message.content
    assert message.content.startswith("Смотри сюда")
    assert [str(item) for item in message.media] == [str(tmp_path / "note.txt")]


async def test_message_tool_leaves_a_plain_url_as_a_link_only(tmp_path):
    from nanobot.agent.tools.message import MessageTool

    sent = []

    async def send(message):
        sent.append(message)

    tool = MessageTool(send_callback=send, default_channel="websocket", default_chat_id="chat-1",
                       workspace=tmp_path, restrict_to_workspace=False)
    await tool.execute(content="Ссылка", media=["https://example.com/page"])

    assert len(sent) == 1
    assert "[Сайт]" not in sent[0].content
    assert [str(item) for item in sent[0].media] == ["https://example.com/page"]


def test_label_follows_the_relay_state(tmp_path, monkeypatch):
    import json
    from nanobot.agent.site_links import site_label, site_metadata, with_origin

    state = tmp_path / "site-preview.json"
    state.write_text(json.dumps({"target": "https://127.0.0.1:4317", "token": "x"}), encoding="utf-8")
    monkeypatch.setenv("NANOBOT_SITE_STATE", str(state))

    assert site_label(URL) == "127.0.0.1:4317"
    assert site_metadata([URL]) == [{"url": URL, "label": "127.0.0.1:4317"}]
    assert with_origin(URL, "https://mini.example/") == "https://mini.example/?t=abc_DEF-123"
    assert with_origin(URL, "http://plain.example") == URL


def test_label_falls_back_to_the_url_host(tmp_path, monkeypatch):
    from nanobot.agent.site_links import site_label

    monkeypatch.setenv("NANOBOT_SITE_STATE", str(tmp_path / "missing.json"))
    assert site_label(URL) == "s.d.agent.wwire.su"


def test_a_loopback_link_names_its_own_target():
    from nanobot.agent.site_links import loopback_target

    assert loopback_target("site:http://localhost:7657") == "http://127.0.0.1:7657"
    assert loopback_target("http://127.0.0.1:4317/m/x?t=1") == "http://127.0.0.1:4317"
    assert loopback_target("https://localhost:8443/") == "https://127.0.0.1:8443"
    assert loopback_target("http://[::1]:9000/") == "http://::1:9000"
    assert loopback_target("https://s.d.agent.wwire.su/?t=1") is None
    assert loopback_target("https://github.com/") is None


async def test_the_relay_opens_a_target_for_a_local_caller(tmp_path):
    import json

    import aiohttp

    from nanobot.webui.site_preview import SitePreviewServer, SitePreviewSettings

    server = SitePreviewServer(SitePreviewSettings(port=0), tmp_path / "state.json")
    await server.start()
    try:
        first = aiohttp.ClientSession()
        try:
            async with first.post(
                f"{server.origin()}/__ss/open", json={"target": "127.0.0.1:7657"},
            ) as response:
                assert response.status == 403
        finally:
            await first.close()

        server.open("127.0.0.1:1")
        state = json.loads((tmp_path / "state.json").read_text())
        assert state["key"] and state["port"] == server.port

        session = aiohttp.ClientSession()
        try:
            async with session.post(
                f"{server.origin()}/__ss/open",
                json={"target": "127.0.0.1:7657"},
                headers={"X-SS-Key": state["key"]},
            ) as response:
                assert response.status == 200
                body = await response.json()
                assert body["target"] == "127.0.0.1:7657"
                assert "?t=" in body["url"]
            async with session.post(
                f"{server.origin()}/__ss/open",
                json={"target": "nonsense"},
                headers={"X-SS-Key": state["key"]},
            ) as response:
                assert response.status == 400
        finally:
            await session.close()
    finally:
        await server.stop()


async def test_every_open_mints_a_fresh_token(tmp_path):
    import json

    import aiohttp

    from nanobot.webui.site_preview import SitePreviewServer, SitePreviewSettings

    server = SitePreviewServer(SitePreviewSettings(port=0), tmp_path / "state.json")
    await server.start()
    try:
        server.open("https://127.0.0.1:7667")
        key = json.loads((tmp_path / "state.json").read_text())["key"]
        first = server.url()
        session = aiohttp.ClientSession()
        try:
            async with session.post(
                f"{server.origin()}/__ss/open",
                json={"target": "https://127.0.0.1:7667"},
                headers={"X-SS-Key": key},
            ) as response:
                body = await response.json()
                assert "reused" not in body
                assert body["url"] != first
                assert body["url"] == server.url()
        finally:
            await session.close()
    finally:
        await server.stop()


async def test_telegram_gets_a_button_without_the_markdown_label(tmp_path, monkeypatch):
    import json

    from nanobot.agent.tools.message import MessageTool

    state = tmp_path / "site-preview.json"
    state.write_text(json.dumps({"target": "https://127.0.0.1:7667", "token": "x"}), encoding="utf-8")
    monkeypatch.setenv("NANOBOT_SITE_STATE", str(state))

    sent = []

    async def send(message):
        sent.append(message)

    tool = MessageTool(send_callback=send, default_channel="telegram", default_chat_id="1",
                       workspace=tmp_path, restrict_to_workspace=False)
    await tool.execute(content="Консоль", media=[f"site:{URL}"])

    assert "Сайт" not in sent[0].content
    assert "site:" not in sent[0].content
    assert sent[0].metadata["site_links"] == [{"url": URL, "label": "127.0.0.1:7667"}]


async def test_websocket_still_gets_the_embed_link(tmp_path):
    from nanobot.agent.tools.message import MessageTool

    sent = []

    async def send(message):
        sent.append(message)

    tool = MessageTool(send_callback=send, default_channel="websocket", default_chat_id="1",
                       workspace=tmp_path, restrict_to_workspace=False)
    await tool.execute(content="Консоль", media=[f"site:{URL}"])

    assert f"[Сайт](site:{URL})" in sent[0].content
