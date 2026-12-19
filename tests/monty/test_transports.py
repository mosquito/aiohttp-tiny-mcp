import json

import pytest
from pydantic import BaseModel

from aiohttp_tiny_mcp import AdapterSet, Registry
from aiohttp_tiny_mcp.testing import connect, over_http

pytest.importorskip("pydantic_monty")
from aiohttp_tiny_mcp.monty import CodeMode  # noqa: E402


class Number(BaseModel):
    value: int


@pytest.mark.parametrize("transport", [connect, over_http])
@pytest.mark.parametrize("version", AdapterSet.default().versions)
async def test_program_on_each_revision(version, transport):
    registry = Registry("test", "1", extensions=[CodeMode()])

    @registry.tool
    async def double(args: Number):
        return {"value": args.value * 2}

    @registry.tool
    async def fail(args: Number):
        raise ValueError("Invalid input.")

    code = """
import tools
a = await tools.double(value=21)
try:
    await tools.fail(value=1)
except ToolError:
    b = "handled"
[a["value"], b]
"""
    async with transport(registry, adapter=version) as client:
        tools = {t.name: t for t in await client.list_tools()}
        assert tools["code_mode"].input_schema["properties"]["code"]["x-multiline"] is True
        guide = await client.read_resource("code-mode://guide")
        assert "import sandbox" in guide.contents[0].text
        for _ in range(2):
            result = await client.call_tool("code_mode", {"code": code})
            assert not result.is_error, result
            assert json.loads(result.content[0].text) == [42, "handled"]
