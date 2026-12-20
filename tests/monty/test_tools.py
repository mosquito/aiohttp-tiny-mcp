import asyncio

import pytest
from pydantic import BaseModel

from aiohttp_tiny_mcp import CallToolResult, ImageContent, Registry, TextContent
from aiohttp_tiny_mcp.testing import connect

pytest.importorskip("pydantic_monty")
from aiohttp_tiny_mcp.monty import CodeMode  # noqa: E402


class Data(BaseModel):
    name: str = "item"


async def echo(args: Data):
    return {"value": args.name}


async def test_exact_names_and_results(run_code):
    registry = Registry("test", "1", extensions=[CodeMode()])
    for name in ("search", "call", "one-two"):
        registry.tool(echo, name=name)

    @registry.tool
    async def content(args: Data):
        image = ImageContent(data="QQ==", mime_type="image/png")
        if args.name == "error":
            return CallToolResult.failure("Controlled failure")
        if args.name == "text":
            return "text"
        if args.name == "binary":
            return CallToolResult(content=[image])
        return CallToolResult(content=[TextContent(text="caption"), image])

    result = await run_code(
        registry,
        """
import tools
a = await tools.search(name="text")
b = await tools.call("one-two", name=a["value"])
c = await tools.call("call", name=b["value"])
try:
    await tools.content(name="error")
except ToolError as e:
    message = str(e)
text = await tools.content(name=c["value"])
[message, text, await tools.content(name="binary"), await tools.content()]
""",
    )
    image = {"type": "image", "data": "QQ==", "mimeType": "image/png"}
    assert result == [
        "Controlled failure",
        "text",
        image,
        [{"type": "text", "text": "caption"}, image],
    ]


async def test_nested_error_keeps_the_direct_message():
    registry = Registry("test", "1", extensions=[CodeMode(max_result_bytes=1024)])

    @registry.tool
    async def fail(args: Data):
        return CallToolResult(
            content=[TextContent(text=args.name), TextContent(text="Check the input.")],
            is_error=True,
        )

    code = """
import tools
try:
    await tools.fail(name=message)
except ToolError as exc:
    detail = str(exc)
detail
"""
    async with connect(registry) as client:
        message = "a" * 600 + " final detail"
        direct = await client.call_tool("fail", {"name": message})
        nested = await client.call_tool("code_mode", {"code": f"message = {message!r}\n{code}"})
        assert direct.is_error and not nested.is_error
        assert nested.structured_content == "\n".join(block.text for block in direct.content)
        large = await client.call_tool("code_mode", {"code": "message = 'é' * 513\n" + code})
        assert large.structured_content == "Error message exceeds 1024 bytes."


@pytest.mark.parametrize("names", [set(), {"other"}])
async def test_filters(run_code, names):
    registry = Registry("test", "1", extensions=[CodeMode(tools=names)])
    registry.tool(echo)
    for code in ('tools.call("code_mode")', 'tools.call("echo")', "tools.echo()"):
        error = await run_code(registry, "import tools\nawait " + code, error=True)
        assert "unavailable" in error or "AttributeError" in error


async def test_only_awaited_calls_run(run_code):
    registry = Registry("test", "1", extensions=[CodeMode()])
    writes = []

    @registry.tool
    async def write(args: Data):
        writes.append(args.name)
        return args.name

    result = await run_code(
        registry,
        """
import tools
unused = tools.write(name="unused")
pending = tools.call("write", name="first")
second = await tools.write(name="second")
await pending
""",
    )
    assert result == "first"
    assert writes == ["second", "first"]
    await run_code(
        registry,
        "import asyncio, tools\nawait asyncio.gather(tools.write(), return_exceptions=True)",
        error=True,
    )
    assert writes == ["second", "first"]


async def test_concurrency_and_call_limit(run_code):
    mode = CodeMode(concurrency=8, max_calls=32)
    registry = Registry("test", "1", extensions=[mode])
    active = peak = count = 0
    ready = asyncio.Event()

    @registry.tool
    async def work(args: Data):
        nonlocal active, peak, count
        active += 1
        count += 1
        peak = max(active, peak)
        if active == 8:
            ready.set()
        await ready.wait()
        await asyncio.sleep(0)
        active -= 1
        return args.name

    result = await run_code(
        registry,
        """
import tools, asyncio
results = await asyncio.gather(*[tools.work(name=str(i)) for i in range(9)])
for i in range(23):
    await tools.work()
try:
    await tools.work()
except ToolError as exc:
    error = str(exc)
[list(results), error]
""",
    )
    assert result == [[str(i) for i in range(9)], "The program reached its call limit."]
    assert peak == 8
    assert count == 32


async def test_data_limits(run_code):
    registry = Registry(
        "test", "1", extensions=[CodeMode(max_argument_bytes=20, max_result_bytes=8)]
    )
    seen = []

    @registry.tool
    async def echo(args: Data):
        seen.append(args.name)
        return "x" * 10

    for code, expected in (
        ("tools.echo(name='é'*6)", "Arguments"),
        ("tools.echo()", "Result"),
        ("tools.echo('test')", "by name"),
    ):
        message = await run_code(registry, "import tools\nawait " + code, error=True)
        assert expected in message and "<locals>" not in message
    assert seen == ["item"]
