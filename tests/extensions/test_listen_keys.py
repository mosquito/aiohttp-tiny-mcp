"""An extension declares its own key in the filter of `subscriptions/listen`."""

from __future__ import annotations

import asyncio

import pytest

from aiohttp_tiny_mcp import Client, Exchange, Extension, Registry
from aiohttp_tiny_mcp.server.subscriptions import relays
from aiohttp_tiny_mcp.testing import pick, serving

pytestmark = pytest.mark.timeout(15)

MODERN = "2026-07-28"
MESSAGE = "notifications/chat/message"
ROOMS = "example.org/chat"


async def public_rooms(rooms: list[str], ex: Exchange) -> list[str]:
    return [room for room in rooms if not room.startswith("private-")]


def chat() -> Extension:
    extension = Extension(ROOMS)
    extension.notification(MESSAGE, topic="room", listen="rooms", accept=public_rooms)
    return extension


def test_a_listen_key_needs_an_accept_function_and_a_topic():
    extension = Extension(ROOMS)
    with pytest.raises(ValueError, match="together"):
        extension.notification(MESSAGE, topic="room", listen="rooms")
    with pytest.raises(ValueError, match="together"):
        extension.notification(MESSAGE, topic="room", accept=public_rooms)
    with pytest.raises(ValueError, match="topic field"):
        extension.notification(MESSAGE, listen="rooms", accept=public_rooms)
    assert extension.notifications == {}


@pytest.mark.parametrize(
    "key",
    ["methods", "resourceSubscriptions", "toolsListChanged", "promptsListChanged", "_meta", ""],
)
def test_a_listen_key_cannot_replace_a_protocol_key(key):
    with pytest.raises(ValueError, match="listen key"):
        Extension(ROOMS).notification(MESSAGE, topic="room", listen=key, accept=public_rooms)


def test_a_listen_key_belongs_to_one_notification():
    extension = chat()
    with pytest.raises(ValueError, match="duplicate listen key"):
        extension.notification(
            "notifications/chat/typing", topic="room", listen="rooms", accept=public_rooms
        )
    registry = Registry("chat", "1")
    registry.extension(extension)
    other = Extension("example.org/other")
    other.notification(
        "notifications/other/event", topic="room", listen="rooms", accept=public_rooms
    )
    with pytest.raises(ValueError, match="duplicate listen key"):
        registry.extension(other)


def test_a_notification_cannot_be_declared_two_times():
    extension = Extension(ROOMS, notifications=[MESSAGE])
    with pytest.raises(ValueError, match="duplicate broadcast"):
        extension.notification(MESSAGE, topic="room", listen="rooms", accept=public_rooms)


def test_an_event_with_a_listen_key_matches_only_the_accepted_topics():
    event = {"jsonrpc": "2.0", "method": MESSAGE, "params": {"room": "general"}}
    fields, keys = {MESSAGE: "room"}, {MESSAGE: "rooms"}
    assert relays(event, {"rooms": ["general"]}, fields, keys)
    assert not relays(event, {"rooms": ["random"]}, fields, keys)
    assert not relays(event, {"methods": [MESSAGE]}, fields, keys)
    assert not relays(event, {}, fields, keys)


async def test_a_listener_gets_the_topics_that_the_extension_accepted():
    registry = Registry("chat", "1")
    registry.extension(chat())
    async with serving(registry) as url:
        async with Client(url, pick(MODERN)) as client:
            stream = client.listen(
                methods=[MESSAGE], extra={"rooms": ["general", "private-board", "general"]}
            )
            reading = asyncio.ensure_future(stream.__anext__())
            while not client.accepted:
                await asyncio.sleep(0.01)
            assert client.accepted == {"rooms": ["general"]}
            await registry.broadcast(MESSAGE, {"room": "private-board", "text": "secret"})
            await registry.broadcast(MESSAGE, {"room": "general", "text": "hello"})
            frame = await asyncio.wait_for(reading, 5)
            await stream.aclose()
    assert frame["method"] == MESSAGE
    assert frame["params"]["text"] == "hello"


def test_the_capabilities_list_only_the_notifications_without_a_listen_key():
    extension = chat()
    extension.notification("notifications/chat/notice")
    registry = Registry("chat", "1")
    registry.extension(extension)
    declared = pick(MODERN).capabilities(registry)["extensions"][ROOMS]
    assert declared == {"notifications": {"notifications/chat/notice": None}}
    assert registry.open_broadcasts == {"notifications/chat/notice"}
    assert registry.broadcasts == {"notifications/chat/notice", MESSAGE}
