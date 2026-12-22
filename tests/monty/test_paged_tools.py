import asyncio
import json

import pytest
from pydantic import BaseModel

from aiohttp_tiny_mcp import (
    AdapterSet,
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
EXPECTED = [[{"name": "a"}], "a+/=", [{"name": "end"}], None, None, None, []]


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


FOR = """
import tools
c = await tools.rows(group="a")
pages = []
for page in c:
    pages.append(page)
[pages, c.next_cursor, c.done]
"""


@pytest.mark.parametrize("push", [True, False])
async def test_for_asks_between_pages(push):
    calls = []
    store = MemorySessionStore()

    def node():
        return server(calls, ask=True, store=store, max_calls=3)

    if push:
        async with connect(node(), adapter="2025-11-25", answers={"Read more": {}}) as client:
            result = await client.call_tool("code_mode", {"code": FOR})
    else:
        async with over_http(node()) as client:
            asked = await client.call_tool("code_mode", {"code": FOR})
        (key,) = asked["inputRequests"]
        async with over_http(node()) as client:
            result = await client.call_tool(
                "code_mode",
                {"code": FOR},
                request_state=asked["requestState"],
                input_responses={key: elicit_accept({})},
            )
    assert json.loads(result.content[0].text) == [
        [[{"name": "a"}], [], [{"name": "end"}]],
        None,
        True,
    ]
    assert calls == [("a", None), ("a", "a+/="), ("a", "a+/="), ("a", "last")]


async def test_for_cannot_ask_while_other_calls_run():
    calls = []
    registry = server(calls, ask=True, store=MemorySessionStore())

    class Empty(BaseModel):
        pass

    @registry.tool
    async def slow(args: Empty) -> int:
        await asyncio.sleep(0.2)
        return 1

    code = """
import asyncio, tools

async def read():
    try:
        for page in await tools.rows(group="a"):
            pass
    except ToolError as exc:
        return str(exc)

await asyncio.gather(tools.slow(), read())
"""
    async with over_http(registry) as client:
        result = await client.call_tool("code_mode", {"code": code})
    other, error = json.loads(result.content[0].text)
    assert error.startswith("A for loop over a cursor cannot ask the user")
    assert other == 1


async def test_cursor_catalogue_and_continuation():
    calls = []
    async with connect(server(calls, max_calls=1)) as client:
        catalogue = await client.read_resource("code-mode://tools")
        entry = next(t for t in json.loads(catalogue.contents[0].text) if t["name"] == "find-rows")
        assert entry["returns"] == "Cursor[{name: str}]"
        assert "cursor: str | None = None" in entry["signature"]
        assert "fetch_all() -> list[T]" in entry["cursor"]
        assert "tools.call('find-rows'" in entry["signature"]
        guide = await client.read_resource("code-mode://guide")
        for member in ("items()", "next()", "fetch_all()", "next_cursor"):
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
        assert result.structured_content == [{"name": "end"}]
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
            [{"name": "b"}, {"name": "end"}],
        ]
    assert [token for group, token in calls if group == "a"] == [None]
    assert [token for group, token in calls if group == "b"] == [None, "a+/=", "last"]


async def test_fetch_all_preserves_list_items(run_code):
    registry = Registry("demo", "1", extensions=[CodeMode()])

    @registry.tool
    async def batches(args: Query) -> Page[list[int]]:
        if args.cursor is None:
            return Page(items=[[1, 2], []], next_cursor="last")
        return Page(items=[[3]])

    code = 'import tools\nc = await tools.batches(group="a")\nawait c.fetch_all()'
    assert await run_code(registry, code) == [[1, 2], [], [3]]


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


@pytest.mark.parametrize("version", AdapterSet.default().by_version)
@pytest.mark.parametrize("transport", [connect, over_http])
async def test_same_tool_on_every_revision(version, transport):
    calls = []
    args = {"group": "a"}
    expected = [("a", None), ("a", "a+/="), ("a", "last")]
    async with transport(server(calls), adapter=version) as client:
        direct = await client.call_tool("rows", args)
        assert json.loads(direct.content[0].text) == {
            "items": [{"name": "a"}],
            "nextCursor": "a+/=",
        }
        assert calls == expected[:1]
        calls.clear()
        assert [row["name"] async for row in client.iter_tool("rows", args)] == ["a", "end"]
        assert calls == expected
        calls.clear()
        result = await client.call_tool("code_mode", {"code": READ})
        assert json.loads(result.content[0].text) == EXPECTED
        assert calls == expected
        calls.clear()
        early = 'import tools\nc = await tools.rows(group="a")\nawait c.next()'
        result = await client.call_tool("code_mode", {"code": early})
        assert json.loads(result.content[0].text) == [{"name": "a"}]
        assert calls == expected[:1]


@pytest.mark.parametrize("count,size", [(1024, 1), (20, 5000)])
async def test_incremental_total(run_code, count, size):
    mode = CodeMode() if size == 1 else CodeMode(memory_limit=1024**2)
    registry = Registry("demo", "1", extensions=[mode])

    @registry.tool
    async def numbers(args: Query) -> Page[int]:
        start = int(args.cursor or 0)
        end = start + size
        token = str(end) if end < count * size else None
        return Page(items=list(range(start, end)), next_cursor=token)

    start = 'import tools\nc = await tools.numbers(group="a")\n'
    code = (
        start
        + """
total = 0
while (page := await c.next()) is not None:
    total += sum(page)
total
"""
    )
    assert await run_code(registry, code) == sum(range(count * size))
    if size > 1:
        error = await run_code(registry, start + "len(await c.fetch_all())", error=True)
        assert "memory" in error.lower()


async def test_cursor_output_limit(run_code):
    registry = server([], max_output_bytes=12)
    error = await run_code(registry, READ, error=True)
    assert "Output exceeds 12 bytes" in error


async def test_cursor_in_output(run_code):
    code = """
import tools
new = await tools.rows(group="a")
read = await tools.call("find-rows", group="b")
await read.next()
done = await tools.rows(group="c", cursor="last")
await done.next()
{"new": new, "nested": [(read, 1)], "done": done, "text": [repr(new), str(read), f"{done}"]}
"""
    calls = []
    new = "Cursor(tool='rows', arguments={'group': 'a'}, cursor=None, done=False)"
    read = "Cursor(tool='find-rows', arguments={'group': 'b'}, cursor='a+/=', done=False)"
    done = "Cursor(tool='rows', arguments={'group': 'c'}, cursor=None, done=True)"
    assert await run_code(server(calls), code) == {
        "new": new,
        "nested": [[read, 1]],
        "done": done,
        "text": [new, read, done],
    }
    assert calls == [("b", None), ("c", "last")]


async def test_other_class_in_output(run_code):
    code = "class Cursor:\n    pass\nCursor()"
    assert await run_code(server([]), code, error=True) == "Output must be a JSON value."


async def test_items_skip_empty_pages_and_resume_after_break(run_code):
    registry = Registry("demo", "1", extensions=[CodeMode(max_calls=3)])
    tokens = []

    @registry.tool
    async def batches(args: Query) -> Page[list[int]]:
        tokens.append(args.cursor)
        if args.cursor is None:
            return Page(items=[[1], [], [2], [3]], next_cursor="empty")
        if args.cursor == "empty":
            return Page(items=[], next_cursor="last")
        return Page(items=[[4], [5], [6]])

    code = """
import tools
cursor = await tools.batches(group="a")
for first in cursor.items():
    break
small = await cursor.take(1)
for page in cursor:
    break
for last in cursor.items():
    break
[first, small, page, last, await cursor.fetch_all(), [x for x in cursor.items()]]
"""
    assert await run_code(registry, code) == [[1], [[]], [[2], [3]], [4], [[5], [6]], []]
    assert tokens == [None, "empty", "last"]
