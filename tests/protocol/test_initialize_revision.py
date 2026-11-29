"""The `initialize` result names only a revision that the server serves."""

from __future__ import annotations

import asyncio
import json
from typing import Any

import pytest
from aiohttp.test_utils import TestClient, TestServer
from pydantic import BaseModel

from aiohttp_tiny_mcp import Endpoint, Exchange, Registry
from aiohttp_tiny_mcp.protocol.selection import AdapterSet
from aiohttp_tiny_mcp.protocol.v2024_11_05 import Adapter2024_11_05
from aiohttp_tiny_mcp.protocol.v2025_03_26 import Adapter2025_03_26
from aiohttp_tiny_mcp.protocol.v2025_06_18 import Adapter2025_06_18
from aiohttp_tiny_mcp.protocol.v2025_11_25 import Adapter2025_11_25
from aiohttp_tiny_mcp.server.stdio import serve_stdio

pytestmark = pytest.mark.timeout(10)

OLDER = {
    "2025-06-18": Adapter2025_06_18,
    "2025-03-26": Adapter2025_03_26,
    "2024-11-05": Adapter2024_11_05,
}


class Nothing(BaseModel):
    pass


def registry() -> Registry:
    built = Registry("revision", "1")

    @built.tool
    async def revision(args: Nothing, ex: Exchange) -> str:
        """Report the adapter that serves this call."""
        return ex.adapter.version

    return built


def initialize(offered: str) -> dict[str, Any]:
    return {
        "jsonrpc": "2.0",
        "id": 1,
        "method": "initialize",
        "params": {
            "protocolVersion": offered,
            "clientInfo": {"name": "revision-test", "version": "1"},
            "capabilities": {},
        },
    }


CALL = {
    "jsonrpc": "2.0",
    "id": 2,
    "method": "tools/call",
    "params": {"name": "revision", "arguments": {}},
}


async def over_stdio(adapters: AdapterSet, offered: str) -> tuple[str, str]:
    """Return the revision that the server names and the adapter that serves the next call."""
    reader = asyncio.StreamReader()
    for message in (initialize(offered), CALL):
        reader.feed_data((json.dumps(message) + "\n").encode())
    reader.feed_eof()
    outputs: list[dict[str, Any]] = []
    await serve_stdio(registry(), reader, outputs.append, adapters=adapters)
    replies = {reply["id"]: reply for reply in outputs if "id" in reply}
    return (
        replies[1]["result"]["protocolVersion"],
        replies[2]["result"]["content"][0]["text"],
    )


async def over_http(adapters: AdapterSet, offered: str) -> tuple[str, str]:
    """As `over_stdio`. The `initialize` request has no `MCP-Protocol-Version` header."""
    endpoint = Endpoint(registry(), adapters=adapters)
    async with TestClient(TestServer(endpoint.app())) as client:
        opened = await client.post("/mcp", json=initialize(offered))
        assert opened.status == 200, await opened.text()
        named = (await opened.json())["result"]["protocolVersion"]
        headers = {"MCP-Protocol-Version": named}
        if "Mcp-Session-Id" in opened.headers:
            headers["Mcp-Session-Id"] = opened.headers["Mcp-Session-Id"]
        called = await client.post("/mcp", json=CALL, headers=headers)
        # The server must accept the revision that it named.
        assert called.status == 200, await called.text()
        return named, (await called.json())["result"]["content"][0]["text"]


TRANSPORTS = pytest.mark.parametrize("transport", [over_stdio, over_http])


@TRANSPORTS
@pytest.mark.parametrize("version", OLDER)
async def test_a_server_with_one_older_revision_names_that_revision(transport, version: str):
    named, served = await transport(AdapterSet([OLDER[version]()]), "2025-11-25")

    assert named == version
    assert served == version


@TRANSPORTS
async def test_a_revision_that_the_set_does_not_hold_is_not_named(transport):
    adapters = AdapterSet([Adapter2025_11_25(), Adapter2024_11_05()])

    named, served = await transport(adapters, "2025-06-18")

    assert named == "2025-11-25"
    assert served == "2025-11-25"


@TRANSPORTS
@pytest.mark.parametrize("version", ["2025-11-25", *OLDER])
async def test_a_revision_that_the_set_holds_is_named(transport, version: str):
    named, served = await transport(AdapterSet.default(), version)

    assert named == version
    assert served == version


@TRANSPORTS
async def test_an_unknown_revision_gets_the_stable_revision(transport):
    named, served = await transport(AdapterSet.default(), "2099-01-01")

    assert named == "2025-11-25"
    assert served == "2025-11-25"
