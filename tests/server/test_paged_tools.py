import json

import pytest
from pydantic import BaseModel, Field

from aiohttp_tiny_mcp import AdapterSet, Extension, Page, Registry
from aiohttp_tiny_mcp.testing import connect


class Query(BaseModel):
    group: str
    cursor: str | None = None


class Row(BaseModel):
    name: str


class Missing(BaseModel):
    pass


class Required(BaseModel):
    cursor: str | None


class Number(BaseModel):
    cursor: int | None = None


class Alias(BaseModel):
    cursor: str | None = Field(None, alias="after")


@pytest.mark.parametrize("model", [Missing, Required, Number, Alias])
def test_invalid_page_arguments(model):
    async def invalid(args: model) -> Page[int]:
        return Page(items=[])

    for owner in (Registry("demo", "1"), Extension("demo/pages")):
        with pytest.raises(TypeError, match="invalid.*cursor"):
            owner.tool(invalid)


@pytest.mark.parametrize("version", AdapterSet.default().by_version)
async def test_one_page_per_call(version):
    calls = []
    extension = Extension("demo/pages")

    @extension.tool(name="more")
    async def rows(args: Query) -> Page[Row]:
        """Find rows in a group."""
        calls.append(args.cursor)
        if args.cursor is None:
            return Page(items=[], next_cursor="a+/=")
        return Page(items=[Row(name=args.group)])

    registry = Registry("demo", "1", extensions=[extension])
    registry.tool(rows)

    @registry.tool
    async def ordinary(args: Missing) -> dict:
        return {"items": [], "nextCursor": "other"}

    async with connect(registry, adapter=version) as client:
        tools = {tool.name: tool for tool in await client.list_tools()}
        assert not registry.tools["ordinary"].paged
        assert "nextCursor" not in tools["ordinary"].description
        for name in ("rows", "more"):
            calls.clear()
            definition = tools[name]
            assert "Find rows" in definition.description
            assert "nextCursor" in definition.description
            assert "cursor" in definition.input_schema["properties"]
            result = await client.call_tool(name, {"group": "test"})
            assert calls == [None]
            first = json.loads(result.content[0].text)
            assert first == {"items": [], "nextCursor": "a+/="}
            result = await client.call_tool(name, {"group": "test", "cursor": first["nextCursor"]})
            assert calls == [None, "a+/="]
            last = json.loads(result.content[0].text)
            assert last["items"] == [{"name": "test"}]
            assert last.get("nextCursor") is None
            if version in ("2024-11-05", "2025-03-26"):
                assert result.structured_content is None
                assert definition.output_schema is None
            else:
                assert result.structured_content == last
                assert {"items", "nextCursor"} <= definition.output_schema["properties"].keys()
