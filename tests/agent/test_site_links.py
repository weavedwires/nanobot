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


def test_a_loopback_link_names_its_own_target():
    from nanobot.agent.site_links import loopback_target

    assert loopback_target("site:http://localhost:7657") == "http://127.0.0.1:7657"
    assert loopback_target("http://127.0.0.1:4317/m/x?t=1") == "http://127.0.0.1:4317/m/x?t=1"
    assert loopback_target("https://localhost:8443/") == "https://127.0.0.1:8443/"
    assert loopback_target("http://[::1]:9000/") == "http://::1:9000/"
    assert loopback_target("https://s.d.agent.wwire.su/?t=1") is None
    assert loopback_target("https://github.com/") is None


def test_a_loopback_link_keeps_the_page_and_its_own_token():
    from nanobot.agent.site_links import loopback_target

    assert loopback_target("site:127.0.0.1:4321/m/netfix-dpi?t=viewer-token") == (
        "http://127.0.0.1:4321/m/netfix-dpi?t=viewer-token"
    )
    assert loopback_target("http://localhost:4317/deep/path") == "http://127.0.0.1:4317/deep/path"
    assert loopback_target("http://localhost:4317/deep/path#anchor") == "http://127.0.0.1:4317/deep/path"


def test_with_origin_replaces_only_the_https_host():
    from nanobot.agent.site_links import with_origin

    assert with_origin(URL, "https://mini.example/") == "https://mini.example/?t=abc_DEF-123"
    assert with_origin(URL, "http://plain.example") == URL
    assert with_origin(URL, "") == URL


async def test_message_tool_opens_a_loopback_site_on_the_relay(tmp_path):
    from nanobot.agent.tools.message import MessageTool

    class FakePreview:
        def open(self, target: str) -> str:
            return f"https://s.d.agent.wwire.su/?t=opened-{target.rsplit(':', 1)[-1]}"

    sent = []

    async def send(message):
        sent.append(message)

    tool = MessageTool(send_callback=send, default_channel="websocket", default_chat_id="chat-1",
                       workspace=tmp_path, restrict_to_workspace=False, site_preview=FakePreview())
    await tool.execute(content="Смотри", media=["site:http://127.0.0.1:7667"])

    assert "site:https://s.d.agent.wwire.su/?t=opened-7667" in sent[0].content


async def test_telegram_gets_resolved_site_links_without_markdown(tmp_path):
    from nanobot.agent.tools.message import MessageTool

    class FakePreview:
        def open(self, target: str) -> str:
            return "https://s.d.agent.wwire.su/?t=tok"

    sent = []

    async def send(message):
        sent.append(message)

    tool = MessageTool(send_callback=send, default_channel="telegram", default_chat_id="1",
                       workspace=tmp_path, restrict_to_workspace=False, site_preview=FakePreview())
    await tool.execute(content="Консоль", media=["site:http://127.0.0.1:7667"])

    assert "site:" not in sent[0].content
    assert sent[0].metadata["site_links"] == [
        {"url": "https://s.d.agent.wwire.su/?t=tok", "label": "127.0.0.1:7667"}
    ]
