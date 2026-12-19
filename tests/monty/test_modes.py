import asyncio
import sys

import aiohttp
import pytest
from pydantic import BaseModel

from aiohttp_tiny_mcp import Client, ClientError, Registry, StdioClient, serve_stdio
from aiohttp_tiny_mcp.testing import serving

pytest.importorskip("pydantic_monty")
from aiohttp_tiny_mcp.monty import CodeMode  # noqa: E402


class Empty(BaseModel):
    pass


async def native(args: Empty):
    return "native"


async def check(client, expected):
    await client.initialize()
    assert {t.name for t in await client.list_tools()} == expected
    for name in ("code_mode", "native"):
        args = {"code": "import tools\nawait tools.native()"} if name == "code_mode" else {}
        if name in expected:
            assert "native" in (await client.call_tool(name, args)).content[0].text
        else:
            with pytest.raises(ClientError, match="unknown tool"):
                await client.call_tool(name, args)


async def test_http_selection():
    registry = Registry("test", "1", page_size=1, extensions=[CodeMode()])
    registry.tool(native)
    async with serving(registry) as url, aiohttp.ClientSession() as session:

        async def run(query, expected):
            async with Client(url + query, session=session) as client:
                await check(client, expected)

        await asyncio.gather(
            run("", {"native", "code_mode"}),
            run("?tools=code", {"code_mode"}),
            run("?tools=native", {"native"}),
            run("?tools=native&tools=code", {"native", "code_mode"}),
            run(
                "?tools=native&resources=tool",
                {"native", "mcp_resources_list", "mcp_resources_read"},
            ),
        )
        async with session.post(url + "?tools=other", json={}) as response:
            assert response.status == 400


async def test_existing_registry():
    registry = Registry("test", "1")
    registry.tool(native, name="code_mode")
    async with serving(registry) as url, Client(url + "?tools=other") as client:
        await client.initialize()
        assert [t.name for t in await client.list_tools()] == ["code_mode"]
        assert not (await client.call_tool("code_mode", {})).is_error
    for choice in ("other", "code"):
        with pytest.raises(ValueError):
            await serve_stdio(registry, asyncio.StreamReader(), lambda reply: None, tools=choice)


@pytest.mark.parametrize("tools", ["native", "code", None])
async def test_stdio_selection(tools):
    source = f"""
import asyncio
from pydantic import BaseModel
from aiohttp_tiny_mcp import Registry, run_stdio
from aiohttp_tiny_mcp.monty import CodeMode
registry = Registry("test","1",extensions=[CodeMode()])
class Empty(BaseModel):
    pass
@registry.tool
async def native(args: Empty):
    return "native"
asyncio.run(run_stdio(registry,tools={tools!r}))
"""
    async with StdioClient.spawn(sys.executable, "-c", source) as client:
        expected = (
            {"native", "code_mode"}
            if tools is None
            else {"native" if tools == "native" else "code_mode"}
        )
        await check(client, expected)
