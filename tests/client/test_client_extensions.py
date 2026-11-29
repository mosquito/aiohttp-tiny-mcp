"""A client declares extensions where the revision has them."""

from __future__ import annotations

import json
import sys

import pytest
from pydantic import BaseModel

from aiohttp_tiny_mcp import Client, Exchange, Registry
from aiohttp_tiny_mcp.client.stdio import StdioClient
from aiohttp_tiny_mcp.protocol.selection import AdapterSet
from aiohttp_tiny_mcp.protocol.v2025_06_18 import Adapter2025_06_18
from aiohttp_tiny_mcp.protocol.v2025_11_25 import Adapter2025_11_25
from aiohttp_tiny_mcp.testing import pick, serving

pytestmark = pytest.mark.timeout(10)

MODERN = "2026-07-28"
SKILLS = "io.modelcontextprotocol/skills"
DECLARED = {SKILLS: {}, "example.org/manual": {"pages": True}}
ALL = [adapter.version for adapter in AdapterSet.default().adapters]
# The revisions that the HTTP client speaks over Streamable HTTP.
OVER_HTTP = [version for version in ALL if version != "2024-11-05"]


class Nothing(BaseModel):
    pass


def registry() -> Registry:
    built = Registry("echo", "1")

    @built.tool
    async def declared(args: Nothing, ex: Exchange) -> str:
        """Return the capabilities that the server got from the client."""
        return json.dumps(dict(ex.call.client.capabilities), sort_keys=True)

    return built


async def seen(client: Client) -> dict:
    result = await client.call_tool("declared", {})
    return json.loads(result.content[0].text)


@pytest.mark.parametrize("version", ALL)
def test_only_a_revision_with_native_extensions_declares_them(version):
    client = Client("http://127.0.0.1:1/mcp", pick(version), extensions=DECLARED)
    if version == MODERN:
        assert client.capabilities["extensions"] == DECLARED
    else:
        assert "extensions" not in client.capabilities


@pytest.mark.parametrize("version", ALL)
def test_a_client_declares_no_extension_by_default(version):
    client = Client("http://127.0.0.1:1/mcp", pick(version))
    assert client.extensions == {}
    assert "extensions" not in client.capabilities


def test_the_client_keeps_its_own_copy_of_the_settings():
    settings = {"pages": True}
    client = Client(
        "http://127.0.0.1:1/mcp", pick(MODERN), extensions={"example.org/manual": settings}
    )
    settings["pages"] = False
    client.capabilities["extensions"]["example.org/manual"]["pages"] = None
    assert client.capabilities["extensions"] == {"example.org/manual": {"pages": True}}


@pytest.mark.parametrize("version", OVER_HTTP)
async def test_the_server_gets_the_declaration_on_each_modern_request(version):
    async with serving(registry()) as url:
        async with Client(url, pick(version), extensions=DECLARED) as client:
            if version != MODERN:
                await client.initialize()
            for _ in range(2):
                capabilities = await seen(client)
                if version == MODERN:
                    assert capabilities["extensions"] == DECLARED
                else:
                    assert "extensions" not in capabilities


async def test_a_negotiated_modern_revision_sends_the_declaration():
    async with serving(registry()) as url:
        async with Client(url, extensions=DECLARED) as client:
            await client.initialize()
            assert client.negotiated == MODERN
            assert (await seen(client))["extensions"] == DECLARED


async def test_a_negotiated_older_revision_sends_no_declaration():
    older = AdapterSet([Adapter2025_11_25(), Adapter2025_06_18()])
    async with serving(registry(), adapters=older) as url:
        async with Client(url, extensions=DECLARED) as client:
            await client.initialize()
            assert client.negotiated == "2025-11-25"
            assert "extensions" not in await seen(client)


async def test_a_spawned_stdio_client_declares_extensions(tmp_path):
    script = tmp_path / "stdio_declared.py"
    script.write_text(
        """import asyncio
import json
from pydantic import BaseModel
from aiohttp_tiny_mcp import Exchange, Registry, run_stdio

class Empty(BaseModel):
    pass

registry = Registry("echo", "1")

@registry.tool
async def declared(args: Empty, ex: Exchange) -> str:
    return json.dumps(dict(ex.call.client.capabilities))

asyncio.run(run_stdio(registry))
"""
    )
    async with StdioClient.spawn(
        sys.executable, str(script), adapter=pick(MODERN), extensions=DECLARED
    ) as client:
        result = await client.call_tool("declared", {})
        assert json.loads(result.content[0].text)["extensions"] == DECLARED
