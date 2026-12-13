"""Управляющий контракт канала Nextcloud Talk.

Модуль импортируется при обнаружении каналов, поэтому не тянет ни aiohttp,
ни runtime: сам канал подгружается лениво, только когда включён.
"""

from nanobot.channels._manifest import field, required_fields
from nanobot.channels.contracts import ChannelSetupSpec
from nanobot.channels.plugin import ChannelPlugin

from .validation import validate

GROUP_POLICIES = frozenset({"mention", "open"})

PLUGIN = ChannelPlugin(
    name="nctalk",
    display_name="Nextcloud Talk",
    runtime=f"{__package__}.runtime:NcTalkChannel",
    setup=ChannelSetupSpec(
        fields={
            "baseUrl": field(),
            "secret": field("secret"),
            "listenHost": field(default="127.0.0.1"),
            "listenPort": field("int", default=8011),
            "listenPath": field(default="/nctalk"),
            "displayName": field(default="nanobot"),
            "mentionNames": field("list"),
            "allowFrom": field("list"),
            "allowRooms": field("list"),
            "groupPolicy": field("enum", choices=GROUP_POLICIES, default="mention"),
            "replyToMessage": field("bool", default=False),
            "showReasoning": field("bool", default=False),
            "sendToolHints": field("bool", default=True),
            "toolHintMaxLength": field("int", default=0),
            "maxMessageChars": field("int", default=32000),
            "requestTimeout": field("float", default=15.0),
            "verifyTls": field("bool", default=True),
            "davRoot": field(),
            "mediaRoot": field(),
            "maxAttachmentBytes": field("int", default=26214400),
            "attachmentTimeout": field("float", default=30.0),
            "attachmentKeepDays": field("int", default=7),
        },
        required=required_fields("baseUrl", "secret"),
        official_url="https://nextcloud.com/talk/",
        validator=validate,
        verifies_connection=True,
    ),
)

__all__ = ["PLUGIN"]
