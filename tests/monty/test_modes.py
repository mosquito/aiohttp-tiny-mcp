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


@pytest.mark.parametrize("tools", ["native", "code", {"native", "code"}, None])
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
            if tools is None or tools == {"native", "code"}
            else {"native" if tools == "native" else "code_mode"}
        )
        await check(client, expected)


async def single_tool(client):
    caps = (await client.initialize())["capabilities"]
    assert "resources" not in caps and "prompts" not in caps
    assert [t.name for t in await client.list_tools()] == ["code_mode"]
    for name in ("mcp_resources_list", "mcp_resources_read", "mcp_prompts_list", "mcp_prompts_get"):
        with pytest.raises(ClientError, match="unknown tool"):
            await client.call_tool(name, {})
    with pytest.raises(ClientError, match="native resources"):
        await client.read_resource("data://test")
    with pytest.raises(ClientError, match="native prompts"):
        await client.get_prompt("hello", {})
    code = """
import sandbox, resources, prompts
r = await resources.read("data://test")
p = await prompts.get("hello")
[bool(sandbox.guide()), r["contents"][0]["text"], p["messages"][0]["content"]["text"]]
"""
    result = await client.call_tool("code_mode", {"code": code})
    assert result.structured_content == [True, "native", "native"]


async def test_single_tool_and_mixed_clients():
    registry = Registry("test", "1", extensions=[CodeMode()])
    registry.resource("data://test")(native)
    registry.prompt(native, name="hello")
    async with serving(registry) as url:

        async def run(query, resources, prompts):
            async with Client(url + query) as client:
                caps = (await client.initialize())["capabilities"]
                assert ("resources" in caps) is resources
                assert ("prompts" in caps) is prompts
                if resources:
                    assert (await client.read_resource("data://test")).contents[0].text == "native"
                    if not prompts:
                        with pytest.raises(ClientError):
                            await client.read_resource("prompt://hello")
                if prompts:
                    assert [p.name for p in await client.list_prompts()] == ["hello"]

        async with Client(url + "?tools=code&resources=code&prompts=code") as client:
            await asyncio.gather(
                single_tool(client),
                run("?resources=code", False, True),
                run("?prompts=code", True, False),
                run("?resources=code&resources=native&prompts=code&prompts=native", True, True),
            )
        async with aiohttp.ClientSession() as session:
            for query in ("?tools=native&resources=code", "?resources=no", "?prompts=no"):
                async with session.post(url + query, json={}) as response:
                    assert response.status == 400


async def test_single_tool_stdio():
    source = """
import asyncio
from pydantic import BaseModel
from aiohttp_tiny_mcp import Registry, run_stdio
from aiohttp_tiny_mcp.monty import CodeMode
registry = Registry("test", "1", extensions=[CodeMode()])
class Empty(BaseModel):
    pass
@registry.prompt
@registry.resource("data://test")
async def hello(args: Empty):
    return "native"
asyncio.run(run_stdio(registry, tools="code", resources="code", prompts="code"))
"""
    async with StdioClient.spawn(sys.executable, "-c", source) as client:
        await single_tool(client)


@pytest.mark.parametrize("option", ["resources", "prompts"])
async def test_mixed_code_modes_require_an_available_interface(option):
    for enabled in (True, False):
        registry = Registry("test", "1", resource_tools=enabled, extensions=[CodeMode()])
        with pytest.raises(ValueError, match="CodeMode" if enabled else "resource_tools"):
            await serve_stdio(
                registry,
                asyncio.StreamReader(),
                lambda reply: None,
                tools={"native"} if enabled else "code",
                **{option: {"code", "native"}},
            )


@pytest.mark.parametrize("option", ["resources", "prompts"])
async def test_forms_require_code_mode(option):
    registry = Registry("test", "1")
    with pytest.raises(ValueError, match="CodeMode"):
        await serve_stdio(registry, asyncio.StreamReader(), lambda reply: None, **{option: "code"})
    async with serving(registry) as url, aiohttp.ClientSession() as session:
        async with session.post(url + f"?{option}=code", json={}) as response:
            assert response.status == 400
