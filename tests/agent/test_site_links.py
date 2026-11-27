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
    state.write_text(json.dumps({"target": "127.0.0.1:4317", "token": "x"}), encoding="utf-8")
    monkeypatch.setenv("NANOBOT_SITE_STATE", str(state))

    assert site_label(URL) == "127.0.0.1:4317"
    assert site_metadata([URL]) == [{"url": URL, "label": "127.0.0.1:4317"}]
    assert with_origin(URL, "https://mini.example/") == "https://mini.example/?t=abc_DEF-123"
    assert with_origin(URL, "http://plain.example") == URL


def test_label_falls_back_to_the_url_host(tmp_path, monkeypatch):
    from nanobot.agent.site_links import site_label

    monkeypatch.setenv("NANOBOT_SITE_STATE", str(tmp_path / "missing.json"))
    assert site_label(URL) == "s.d.agent.wwire.su"
