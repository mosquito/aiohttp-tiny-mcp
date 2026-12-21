"""Compare complete paged tool reads over HTTP."""

from __future__ import annotations

import argparse
import asyncio
from collections.abc import AsyncIterator, Awaitable, Callable
from functools import partial
from importlib.metadata import version

from mcp import ClientSession
from mcp.client.streamable_http import streamable_http_client
from mcp.server.mcpserver import MCPServer
from pydantic import BaseModel

from aiohttp_tiny_mcp import Client, Endpoint, Page, Registry
from aiohttp_tiny_mcp.testing import pick

from .harness import rounds, table
from .servers import listening, on_uvicorn, quiet

TOKENS = (None, "a+/=", "token-B", "last")
SIZE = 100


class Query(BaseModel):
    cursor: str | None = None


async def numbers(cursor: str | None = None) -> Page[int]:
    index = TOKENS.index(cursor)
    start = index * SIZE
    token = TOKENS[index + 1] if index + 1 < len(TOKENS) else None
    return Page(items=list(range(start, start + SIZE)), next_cursor=token)


async def sdk_items(client: ClientSession) -> AsyncIterator[int]:
    arguments = {}
    while True:
        reply = await client.call_tool("numbers", arguments)
        if reply.is_error or reply.structured_content is None:
            raise RuntimeError(reply.content)
        page = reply.structured_content
        for item in page["items"]:
            yield item
        token = page.get("nextCursor")
        if token is None:
            return
        arguments["cursor"] = token


async def read(client: Client | ClientSession) -> None:
    items = client.iter_tool("numbers", {}) if isinstance(client, Client) else sdk_items(client)
    count = 0
    async for number in items:
        if number != count:
            raise ValueError(f"Expected {count}, received {number}.")
        count += 1
    if count != len(TOKENS) * SIZE:
        raise ValueError(f"Unexpected item count {count}.")


async def compare(server: str, url: str, calls: int) -> None:
    quiet()
    async with (
        streamable_http_client(url) as (reader, writer, *_),
        ClientSession(reader, writer) as sdk,
    ):
        revision = str((await sdk.initialize()).protocol_version)
        async with Client(url, pick(revision)) as client:
            await client.initialize()
            rows: list[tuple[str, Callable[[], Awaitable[object]]]] = [
                ("client.iter_tool", partial(read, client)),
                ("SDK call_tool loop", partial(read, sdk)),
            ]
            for _, call in rows:
                await call()
            results = await rounds(rows, calls=calls, concurrency=1, warmup=2, repeats=3)
            print(table(f"{server} {revision}", results))
            if any(row.failed for row in results):
                raise RuntimeError("A traversal failed.")


async def run(calls: int) -> None:
    registry = Registry("bench", "1")

    @registry.tool(name="numbers")
    async def paged(args: Query) -> Page[int]:
        return await numbers(args.cursor)

    sdk = MCPServer("bench")
    sdk.tool()(numbers)
    print(f"MCP SDK {version('mcp')}. Each call reads {len(TOKENS)} pages of {SIZE} items.")
    async with listening(Endpoint(registry).app("/mcp")) as url:
        await compare("aiohttp-tiny-mcp", url, calls)
    async with on_uvicorn(sdk.streamable_http_app(stateless_http=True)) as url:
        await compare("SDK stateless", url, calls)


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--calls", type=int, default=100)
    asyncio.run(run(parser.parse_args().calls))
