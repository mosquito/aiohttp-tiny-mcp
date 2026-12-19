import json
import re

import pytest
from pydantic import BaseModel

from aiohttp_tiny_mcp import Authorization, Client, ClientError, Principal, Registry, StaticVerifier
from aiohttp_tiny_mcp.testing import serving

pytest.importorskip("pydantic_monty")
from aiohttp_tiny_mcp.monty import CodeMode  # noqa: E402


class Empty(BaseModel):
    pass


class Reading(BaseModel):
    sensor: str


async def test_guide_from_tool_and_resource():
    class Sensors(CodeMode):
        GUIDE = CodeMode.GUIDE + "\nUse the north and south sensors.\n"

    registry = Registry("test", "1", extensions=[Sensors(resources=set())])

    @registry.tool
    async def read(args: Reading):
        return {"value": {"north": 12, "south": 18}[args.sensor]}

    async with serving(registry) as url:
        async with Client(url + "?tools=code") as client:
            await client.initialize()
            (tool,) = await client.list_tools()
            assert tool.name == "code_mode"
            assert "monty" not in tool.description.lower()
            assert "monty" not in CodeMode.GUIDE.lower()
            assert "code-mode://guide" in tool.description
            code = "import sandbox; sandbox.guide()"
            assert code in tool.description
            result = await client.call_tool(tool.name, {"code": code})
            guide = (await client.read_resource("code-mode://guide")).contents[0].text
            assert result.structured_content == guide == Sensors.GUIDE

            discover, combine = re.findall(r"```python\n(.*?)```", guide, re.DOTALL)
            catalogue = await client.call_tool(tool.name, {"code": discover})
            assert catalogue.structured_content["tools"] == ["read"]
            assert catalogue.structured_content["resources"] == []
            answer = await client.call_tool(tool.name, {"code": combine})
            assert answer.structured_content == {"mean": 15}


async def test_resource_visibility():
    mode = CodeMode(tools={"private"}, resources=set(), prompts=set())

    @mode.function(module="stats")
    def score(value: int) -> int:
        return value

    auth = Authorization(
        verifier=StaticVerifier(
            {
                "a": Principal(subject="a", scopes=frozenset({"read"})),
                "b": Principal(subject="b"),
            }
        ),
        resource="https://example.org/mcp",
    )
    registry = Registry("test", "1", auth=auth, extensions=[mode])

    @registry.tool(scopes={"read"})
    async def private(args: Empty):
        return "ok"

    registry.tool(private, name="excluded")
    registry.prompt(private, name="excluded")

    async with serving(registry) as url:
        for user in ("a", "b"):
            headers = {"Authorization": "Bearer " + user}
            async with Client(url + "?tools=code", headers=headers) as client:
                await client.initialize()
                assert [t.name for t in await client.list_tools()] == ["code_mode"]
                resources = await client.list_resources()
                assert {r.uri for r in resources} == {
                    "code-mode://" + group
                    for group in ("modules", "tools", "resources", "prompts", "guide")
                }
                assert all(r.icons for r in resources)
                guide = (await client.read_resource("code-mode://guide")).contents[0]
                assert guide.mime_type == "text/markdown" and "sandbox.budget()" in guide.text
                groups = {}
                for name in ("tools", "resources", "prompts", "modules"):
                    reply = await client.read_resource("code-mode://" + name)
                    assert reply.cache_scope == "private" and reply.ttl_ms == 0
                    groups[name] = [e["name"] for e in json.loads(reply.contents[0].text)]
                assert {"stats.score", "statistics", "csv"} <= set(groups["modules"])
                assert groups["tools"] == (["private"] if user == "a" else [])
                assert groups["resources"] == groups["prompts"] == []
                result = await client.call_tool(
                    "code_mode", {"code": "import sandbox\nsandbox.tools()"}
                )
                assert result.structured_content == groups["tools"]


async def test_native_mode_hides_guide_and_catalogue():
    registry = Registry("test", "1", extensions=[CodeMode()])
    async with serving(registry) as url:
        async with Client(url + "?tools=native&resources=native&resources=tool") as client:
            await client.initialize()
            assert await client.list_resources() == []
            with pytest.raises(ClientError, match="not found"):
                await client.read_resource("code-mode://guide")
            listed = await client.call_tool("mcp_resources_list", {})
            assert listed.structured_content["items"] == []
            reply = await client.call_tool("mcp_resources_read", {"uri": "code-mode://tools"})
            assert reply.is_error
