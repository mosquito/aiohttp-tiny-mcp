import json

import pytest
from pydantic import BaseModel

from aiohttp_tiny_mcp import (
    Exchange,
    MemorySessionStore,
    Page,
    Registry,
    TaskHandle,
    elicit,
    elicit_accept,
)
from aiohttp_tiny_mcp.extensions.tasks import Tasks
from aiohttp_tiny_mcp.testing import connect, over_http

pytest.importorskip("pydantic_monty")
from aiohttp_tiny_mcp.monty import CodeMode  # noqa: E402


class Query(BaseModel):
    group: str
    cursor: str | None = None


class Row(BaseModel):
    name: str


def server(calls, *, ask=False, store=None, **options):
    registry = Registry("demo", "1", session_store=store, extensions=[CodeMode(**options)])

    @registry.tool
    async def rows(args: Query, ex: Exchange) -> Page[Row]:
        calls.append((args.group, args.cursor))
        if args.cursor is None:
            return Page(items=[Row(name=args.group)], next_cursor="a+/=")
        if args.cursor == "a+/=":
            if ask:
                assert (await ex.ask("more", elicit("Read more?"))).accepted
            return Page(items=[], next_cursor="last")
        return Page(items=[Row(name="end")])

    registry.tool(rows, name="find-rows")
    return registry


READ = """
import tools
c = await tools.rows(group="a")
[await c.next(), c.next_cursor, await c.fetch_all(), c.next_cursor,
 await c.next(), await c.next(), await c.fetch_all()]
"""
EXPECTED = [[{"name": "a"}], "a+/=", [[], [{"name": "end"}]], None, None, None, []]


@pytest.mark.parametrize("push", [True, False])
async def test_page_two_asks(push):
    calls = []
    store = MemorySessionStore()

    def node():
        return server(calls, ask=True, store=store, max_calls=3)

    if push:
        async with connect(node(), adapter="2025-11-25", answers={"Read more": {}}) as client:
            result = await client.call_tool("code_mode", {"code": READ})
    else:
        async with over_http(node()) as client:
            asked = await client.call_tool("code_mode", {"code": READ})
        (key,) = asked["inputRequests"]
        async with over_http(node()) as client:
            result = await client.call_tool(
                "code_mode",
                {"code": READ},
                request_state=asked["requestState"],
                input_responses={key: elicit_accept({})},
            )
    assert json.loads(result.content[0].text) == EXPECTED
    assert calls == [("a", None), ("a", "a+/="), ("a", "a+/="), ("a", "last")]


async def test_cursor_catalogue_and_continuation():
    calls = []
    async with connect(server(calls, max_calls=1)) as client:
        catalogue = await client.read_resource("code-mode://tools")
        entry = next(t for t in json.loads(catalogue.contents[0].text) if t["name"] == "find-rows")
        assert entry["returns"] == "Cursor[{name: str}]"
        assert "tools.call('find-rows'" in entry["signature"]
        guide = await client.read_resource("code-mode://guide")
        for member in ("next()", "fetch_all()", "next_cursor"):
            assert member in entry["cursor"] and member in guide.contents[0].text
        code = """
import tools
unused = await tools.rows(group="unused")
c = await tools.call("find-rows", group="a")
[await c.next(), c.next_cursor]
"""
        result = await client.call_tool("code_mode", {"code": code})
        assert result.structured_content == [[{"name": "a"}], "a+/="]
        assert calls == [("a", None)]
    token = result.structured_content[1]
    code = f"""
import tools
c = await tools.rows(group='a', cursor={token!r})
await c.fetch_all()
"""
    async with connect(server(calls, tools={"find-rows"})) as client:
        result = await client.call_tool("code_mode", {"code": code})
        assert result.is_error
        assert calls == [("a", None)]
    async with connect(server(calls, max_calls=2)) as client:
        result = await client.call_tool("code_mode", {"code": code})
        assert result.structured_content == [[], [{"name": "end"}]]
        assert calls == [("a", None), ("a", "a+/="), ("a", "last")]


async def test_independent_cursors():
    calls = []
    code = """
import asyncio, tools
a = await tools.rows(group="a")
b = await tools.call("find-rows", group="b")
await asyncio.gather(a.next(), b.fetch_all())
"""
    async with connect(server(calls, max_calls=4)) as client:
        result = await client.call_tool("code_mode", {"code": code})
        assert result.structured_content == [
            [{"name": "a"}],
            [[{"name": "b"}], [], [{"name": "end"}]],
        ]
    assert [token for group, token in calls if group == "a"] == [None]
    assert [token for group, token in calls if group == "b"] == [None, "a+/=", "last"]


async def test_page_errors_and_jobs():
    registry = Registry("demo", "1", extensions=[Tasks(), CodeMode()])

    @registry.tool
    async def job(args: Query, ex: Exchange) -> TaskHandle[Row]:
        async def run():
            return Row(name=args.group)

        return await ex.create_task(run())

    @registry.tool(name="Cursor")
    async def rows(args: Query) -> Page[int]:
        if args.group == "fail":
            raise ValueError("unavailable")
        return Page(items=[1], next_cursor="same")

    code = """
import tools
job = await tools.job(group="a")
c = await tools.Cursor(group="b")
errors = []
for cursor in [await tools.Cursor(group="fail"), await tools.Cursor(group="b", cursor="same")]:
    try:
        await cursor.next()
    except ToolError as exc:
        errors.append(str(exc))
[await job.wait(), await c.next(), errors]
"""
    async with connect(registry) as client:
        result = await client.call_tool("code_mode", {"code": code})
        assert result.structured_content[:2] == [{"name": "a"}, [1]]
        failure, repeat = result.structured_content[2]
        assert "unavailable" in failure and "repeated" in repeat


async def test_page_call_limit():
    calls = []
    async with connect(server(calls, max_calls=1)) as client:
        result = await client.call_tool("code_mode", {"code": READ})
        assert result.is_error and "call limit" in result.content[0].text
        assert calls == [("a", None)]
