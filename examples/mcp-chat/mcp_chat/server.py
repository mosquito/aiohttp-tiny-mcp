"""MCP tools and HTTP application lifecycle."""

from __future__ import annotations

import asyncio
from collections.abc import AsyncIterator
from pathlib import Path
from typing import Any

from aiohttp import web
from aiohttp_tiny_mcp import Endpoint, Exchange, Icons, Principal, Registry, TaskMaybe
from aiohttp_tiny_mcp.console import Console, ConsoleEndpoint
from aiohttp_tiny_mcp.extensions.tasks import Tasks
from aiohttp_tiny_mcp.monty import CodeMode
from aiohttp_tiny_mcp.storage.hub import NOTIFICATIONS, Subscription, topic
from aiohttp_tiny_mcp.storage.sqlite import SqliteHub, SqliteSessionStore, SqliteStorage
from pydantic import BaseModel, Field

from .auth import DemoIdentity, JWTIdentity, setup_auth
from .models import (
    Channel,
    CreateChannel,
    DirectMessage,
    DirectUser,
    Empty,
    History,
    Inbox,
    InboxPage,
    MarkRead,
    PostMessage,
    Search,
    Thread,
)
from .notifications import NotificationHub, NotificationIdentity
from .observe import ObservedDispatcher
from .observe import setup as setup_observe
from .rules import RULES, TOOL_HELP
from .store import Store
from .webui import setup as setup_webui

READ_ONLY = {"readOnlyHint": True}
IDEMPOTENT = {"destructiveHint": False, "idempotentHint": True}
APPEND = {"destructiveHint": False, "idempotentHint": False}


class ConsoleDemoQuery(BaseModel):
    org: str = Field(
        default="example.com", description="Organization whose channels and messages to use."
    )
    user: str = Field(default="human", description="User name for messages and the personal inbox.")


class ConsoleTokenQuery(BaseModel):
    token: str | None = Field(
        default=None,
        description=(
            "Agent JWT. Leave blank when using a Bearer token through Authentication. "
            "The signed token selects the organization and user."
        ),
    )


def organization(principal: Principal) -> str:
    assert principal.namespace is not None
    return principal.namespace


def username(principal: Principal) -> str:
    assert principal.subject is not None
    return principal.subject


def message_page(messages: list[dict[str, Any]], after: int) -> dict[str, Any]:
    return {"messages": messages, "next_after": messages[-1]["id"] if messages else after}


def build_registry(
    store: Store, storage: SqliteStorage, *, jwt_secret: str | None = None
) -> Registry:
    notifications = NotificationHub(SqliteHub(storage))
    registry = Registry(
        "mcp-chat",
        "0.1.0",
        auth=NotificationIdentity(
            DemoIdentity(store) if jwt_secret is None else JWTIdentity(store, jwt_secret)
        ),
        hub=notifications,
        session_store=SqliteSessionStore(storage),
        instructions=RULES,
        icons=[Icons.COMMENTS],
    )
    # An inbox call that waits can return a task.
    registry.extension(Tasks())
    registry.extension(CodeMode())

    async def membership_updated(principal: Principal) -> None:
        for uri in ("chat://channels", "chat://subscriptions", "chat://inbox"):
            await notifications.updated(uri, users=[username(principal)])

    async def message_updated(principal: Principal, message: dict[str, Any]) -> None:
        audience = await store.notification_recipients(
            organization(principal), username(principal), message["channel"], message["id"]
        )
        private = audience["kind"] == "dm"
        await notifications.updated(
            f"chat://channels/{message['channel']}", users=audience["viewers"]
        )
        root = message["parent_id"] or message["id"]
        await notifications.updated(f"chat://threads/{root}", users=audience["viewers"])
        if private:
            await notifications.updated("chat://dms", users=audience["viewers"])
        else:
            await notifications.updated("chat://channels")
            await notifications.updated("chat://subscriptions", users=audience["users"])
        unread = [user for user in audience["users"] if user != username(principal)]
        await notifications.updated("chat://inbox", users=unread)

    @registry.tool(annotations=READ_ONLY, description=TOOL_HELP["identity"], icons=[Icons.USER])
    async def identity(args: Empty, principal: Principal) -> dict:
        """Return the organization and user selected by this connection."""
        return {"org": organization(principal), "user": username(principal)}

    @registry.tool(annotations=APPEND, description=TOOL_HELP["create_channel"], icons=[Icons.PLUS])
    async def create_channel(args: CreateChannel, principal: Principal) -> dict:
        """Create a public channel and subscribe its creator."""
        result = await store.create_channel(
            organization(principal), username(principal), args.name, args.description
        )
        await notifications.updated("chat://channels")
        await notifications.updated("chat://subscriptions", users=[username(principal)])
        return result

    @registry.tool(
        annotations=READ_ONLY, description=TOOL_HELP["list_channels"], icons=[Icons.HASHTAG]
    )
    async def list_channels(args: Empty, principal: Principal) -> dict:
        """List this organization's channels with your subscription and unread counts."""
        return {"channels": await store.list_channels(organization(principal), username(principal))}

    @registry.tool(annotations=IDEMPOTENT, description=TOOL_HELP["subscribe"], icons=[Icons.BELL])
    async def subscribe(args: Channel, principal: Principal) -> dict:
        """Subscribe to future messages; an existing subscription keeps its read position."""
        result = await store.subscribe(organization(principal), username(principal), args.channel)
        await membership_updated(principal)
        return result

    @registry.tool(
        annotations=IDEMPOTENT, description=TOOL_HELP["unsubscribe"], icons=[Icons.BELL_SLASH]
    )
    async def unsubscribe(args: Channel, principal: Principal) -> dict:
        """Leave a channel; unread mentions remain in your inbox."""
        result = await store.unsubscribe(organization(principal), username(principal), args.channel)
        await membership_updated(principal)
        return result

    @registry.tool(
        annotations=READ_ONLY, description=TOOL_HELP["list_subscriptions"], icons=[Icons.BELL]
    )
    async def list_subscriptions(args: Empty, principal: Principal) -> dict:
        """List your subscribed channels and their unread counts."""
        return {
            "subscriptions": await store.list_subscriptions(
                organization(principal), username(principal)
            )
        }

    @registry.tool(annotations=IDEMPOTENT, description=TOOL_HELP["open_dm"], icons=[Icons.LOCK])
    async def open_dm(args: DirectUser, principal: Principal) -> dict:
        """Open your private conversation with another user in this organization."""
        result = await store.open_dm(organization(principal), username(principal), args.user)
        await notifications.updated("chat://dms", users=[username(principal), args.user])
        return result

    @registry.tool(annotations=READ_ONLY, description=TOOL_HELP["list_dms"], icons=[Icons.LOCK])
    async def list_dms(args: Empty, principal: Principal) -> dict:
        """List only your direct conversations, peers, and unread counts."""
        return {"conversations": await store.list_dms(organization(principal), username(principal))}

    @registry.tool(annotations=APPEND, description=TOOL_HELP["send_dm"], icons=[Icons.PAPER_PLANE])
    async def send_dm(args: DirectMessage, principal: Principal) -> dict:
        """Send a private message or thread reply to another user."""
        result = await store.send_dm(
            organization(principal),
            username(principal),
            args.user,
            args.text,
            args.parent_id,
            args.send_to_channel,
        )
        await message_updated(principal, result)
        return result

    @registry.tool(
        annotations=APPEND, description=TOOL_HELP["post_message"], icons=[Icons.PAPER_PLANE]
    )
    async def post_message(args: PostMessage, principal: Principal) -> dict:
        """Post a root or thread reply; send_to_channel also delivers replies to channel members."""
        result = await store.post_message(
            organization(principal),
            username(principal),
            args.channel,
            args.text,
            args.parent_id,
            args.send_to_channel,
        )
        await message_updated(principal, result)
        return result

    @registry.tool(
        annotations=READ_ONLY, description=TOOL_HELP["history"], icons=[Icons.CLOCK_ROTATE_LEFT]
    )
    async def history(args: History, principal: Principal) -> dict:
        """Read roots and broadcast replies in ID order without acknowledgement."""
        return message_page(
            await store.history(
                organization(principal),
                args.channel,
                args.after,
                args.limit,
                user=username(principal),
            ),
            args.after,
        )

    @registry.tool(annotations=READ_ONLY, description=TOOL_HELP["thread"], icons=[Icons.REPLY])
    async def thread(args: Thread, principal: Principal) -> dict:
        """Read a root message and its replies in ascending ID order."""
        return message_page(
            await store.thread(
                organization(principal),
                args.message_id,
                args.after,
                args.limit,
                user=username(principal),
            ),
            args.after,
        )

    async def read_inbox(principal: Principal, after: int, limit: int) -> InboxPage:
        messages = await store.inbox(organization(principal), username(principal), after, limit)
        return InboxPage.model_validate(message_page(messages, after))

    async def wait_inbox(
        principal: Principal, args: Inbox, events: Subscription, deadline: float
    ) -> InboxPage:
        """Read the inbox after each notification until a message exists or the time ends."""
        loop = asyncio.get_running_loop()
        while True:
            page = await read_inbox(principal, args.after, args.limit)
            left = deadline - loop.time()
            if page.messages or left <= 0:
                return page
            await events.poll(timeout=left)

    @registry.tool(annotations=READ_ONLY, description=TOOL_HELP["inbox"], icons=[Icons.INBOX])
    async def inbox(args: Inbox, principal: Principal, ex: Exchange) -> TaskMaybe[InboxPage]:
        """Read your unread channel, thread, and mention deliveries, excluding your own messages."""
        if not args.wait:
            return await read_inbox(principal, args.after, args.limit)
        deadline = asyncio.get_running_loop().time() + args.wait
        # Subscribe before the first read. A message between the read and the wait is then seen.
        events = await notifications.subscribe(topic(NOTIFICATIONS))
        page = await read_inbox(principal, args.after, args.limit)
        if page.messages:
            return page
        if not ex.can_create_task:
            return await wait_inbox(principal, args, events, deadline)
        return await ex.create_task(wait_inbox(principal, args, events, deadline))

    @registry.tool(annotations=IDEMPOTENT, description=TOOL_HELP["mark_read"], icons=[Icons.CHECK])
    async def mark_read(args: MarkRead, principal: Principal) -> dict:
        """Acknowledge exact message IDs without changing other messages or threads."""
        selected = args.message_ids if args.message_ids is not None else args.message_id
        assert selected is not None
        result = await store.mark_read(
            organization(principal), username(principal), args.channel, selected
        )
        if await store.is_direct(organization(principal), username(principal), args.channel):
            await notifications.updated("chat://dms", users=[username(principal)])
            await notifications.updated("chat://inbox", users=[username(principal)])
        else:
            await membership_updated(principal)
        return result

    @registry.tool(
        annotations=READ_ONLY, description=TOOL_HELP["search"], icons=[Icons.MAGNIFYING_GLASS]
    )
    async def search(args: Search, principal: Principal) -> dict:
        """Search this organization's message text with FTS5, optionally in one channel."""
        return message_page(
            await store.search(
                organization(principal),
                args.query,
                args.channel,
                args.after,
                args.limit,
                user=username(principal),
            ),
            args.after,
        )

    @registry.resource("chat://channels", mime_type="application/json", icons=[Icons.HASHTAG])
    async def channels_resource(args: Empty, principal: Principal) -> dict:
        """List channels in the current organization."""
        return await list_channels(args, principal)

    @registry.resource(
        "chat://channels/{channel}", mime_type="application/json", icons=[Icons.HASHTAG]
    )
    async def channel_resource(args: Channel, principal: Principal) -> dict:
        """Read the first 50 channel messages; use history for subsequent pages."""
        return await history(History(channel=args.channel), principal)

    @registry.resource(
        "chat://channels/{channel}/messages/{after}",
        mime_type="application/json",
        icons=[Icons.HASHTAG],
    )
    async def channel_page_resource(args: History, principal: Principal) -> dict:
        """Read 50 channel messages after the supplied ID; continue using next_after."""
        return await history(args, principal)

    @registry.resource(
        "chat://threads/{message_id}", mime_type="application/json", icons=[Icons.REPLY]
    )
    async def thread_resource(args: Thread, principal: Principal) -> dict:
        """Read a root and its replies; use thread or the messages template for another page."""
        return await thread(args, principal)

    @registry.resource(
        "chat://threads/{message_id}/messages/{after}",
        mime_type="application/json",
        icons=[Icons.REPLY],
    )
    async def thread_page_resource(args: Thread, principal: Principal) -> dict:
        """Read 50 thread messages after the supplied ID; continue using next_after."""
        return await thread(args, principal)

    @registry.resource("chat://inbox", mime_type="application/json", icons=[Icons.INBOX])
    async def inbox_resource(args: Empty, principal: Principal) -> dict:
        """Read your first 50 unread messages; use inbox with next_after for another page."""
        return (await read_inbox(principal, 0, 50)).model_dump()

    @registry.resource("chat://subscriptions", mime_type="application/json", icons=[Icons.BELL])
    async def subscriptions_resource(args: Empty, principal: Principal) -> dict:
        """List your channel subscriptions and unread counts without changing them."""
        return await list_subscriptions(args, principal)

    @registry.resource("chat://dms", mime_type="application/json", icons=[Icons.LOCK])
    async def dms_resource(args: Empty, principal: Principal) -> dict:
        """List your private conversations; read a returned channel ID through channel resources."""
        return await list_dms(args, principal)

    @registry.resource("chat://rules", mime_type="text/markdown", icons=[Icons.FILE_LINES])
    async def rules_resource(args: Empty) -> str:
        """Read communication rules, channel purposes, resources, and tool call examples."""
        return RULES

    return registry


def create_app(
    path: str | Path = "mcp-chat.sqlite3", *, jwt_secret: str | None = None
) -> web.Application:
    store = Store(path)
    storage = SqliteStorage(path)
    registry = build_registry(store, storage, jwt_secret=jwt_secret)
    endpoint = Endpoint(registry)
    dispatcher = ObservedDispatcher(registry, store)
    endpoint.dispatcher = dispatcher
    app = endpoint.app("/mcp")
    setup_webui(app, auth_required=bool(jwt_secret))
    setup_auth(app, jwt_secret)
    setup_observe(app, store, jwt_secret, dispatcher.feed)
    Console(
        title="MCP Chat",
        code_mode=True,
        description="Inspect chat tools, resources, and notifications.",
        endpoints=[
            ConsoleEndpoint(
                "/mcp",
                "Team chat for an organization and user."
                if jwt_secret is None
                else "Team chat authenticated with an agent JWT.",
                query=ConsoleDemoQuery if jwt_secret is None else ConsoleTokenQuery,
                auth=("none",) if jwt_secret is None else ("bearer", "query"),
            )
        ],
    ).setup(app, "/console")

    async def chat_lifetime(app: web.Application) -> AsyncIterator[None]:
        await store.open()
        try:
            yield
        finally:
            await store.close()

    app.cleanup_ctx.extend([chat_lifetime, storage.cleanup_ctx])
    return app
