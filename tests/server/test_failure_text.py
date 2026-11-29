"""An exception can supply the failure text that goes to the client."""

from __future__ import annotations

import pytest
from pydantic import BaseModel

from aiohttp_tiny_mcp import Client, ClientError, Exchange, Registry
from aiohttp_tiny_mcp.protocol.core import Outcome, failure_text
from aiohttp_tiny_mcp.protocol.selection import AdapterSet
from aiohttp_tiny_mcp.server.middleware import Handler
from aiohttp_tiny_mcp.testing import pick, serving

pytestmark = pytest.mark.timeout(10)

ALL = [adapter.version for adapter in AdapterSet.default().adapters]
# The revisions that the HTTP client speaks over Streamable HTTP.
OVER_HTTP = [version for version in ALL if version != "2024-11-05"]


class Nothing(BaseModel):
    pass


class OutOfStock(Exception):
    def __mcp_repr__(self) -> str:
        return f"No stock left for {self.args[0]}. Select a different item."


def test_an_exception_without_the_method_keeps_the_usual_text():
    assert failure_text(RuntimeError("kaboom")) == "RuntimeError: kaboom"
    assert failure_text(KeyError("id")) == "KeyError: 'id'"


def test_an_exception_with_the_method_supplies_the_text():
    assert failure_text(OutOfStock("tea")) == "No stock left for tea. Select a different item."


@pytest.mark.parametrize("version", OVER_HTTP)
async def test_a_tool_failure_carries_the_supplied_text(version):
    registry = Registry("shop", "1")

    @registry.tool
    async def order(args: Nothing) -> str:
        raise OutOfStock("tea")

    @registry.tool
    async def boom(args: Nothing) -> str:
        raise RuntimeError("kaboom")

    async with serving(registry) as url:
        async with Client(url, pick(version)) as client:
            await client.initialize()
            supplied = await client.call_tool("order", {})
            usual = await client.call_tool("boom", {})

    assert supplied.is_error is True
    assert supplied.content[0].text == "No stock left for tea. Select a different item."
    assert usual.is_error is True
    assert usual.content[0].text == "RuntimeError: kaboom"


@pytest.mark.parametrize("version", OVER_HTTP)
async def test_a_resource_failure_carries_the_supplied_text(version):
    registry = Registry("shop", "1")

    @registry.resource("shop://stock")
    async def stock(args: Nothing) -> str:
        raise OutOfStock("tea")

    async with serving(registry) as url:
        async with Client(url, pick(version)) as client:
            await client.initialize()
            with pytest.raises(ClientError, match="^No stock left for tea"):
                await client.read_resource("shop://stock")


@pytest.mark.parametrize("version", OVER_HTTP)
async def test_a_middleware_failure_carries_the_supplied_text(version):
    async def refuse(ex: Exchange, handler: Handler) -> Outcome:
        raise OutOfStock("tea")

    registry = Registry("shop", "1", middlewares=[refuse])

    @registry.tool
    async def order(args: Nothing) -> str:
        return "done"

    async with serving(registry) as url:
        async with Client(url, pick(version)) as client:
            with pytest.raises(ClientError, match="^No stock left for tea"):
                await client.call_tool("order", {})
