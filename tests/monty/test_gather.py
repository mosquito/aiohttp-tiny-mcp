import asyncio
import json

import pytest
from pydantic import BaseModel

from aiohttp_tiny_mcp import (
    Exchange,
    Registry,
    elicit,
    elicit_accept,
    elicit_cancel,
    elicit_decline,
)
from aiohttp_tiny_mcp.testing import over_http

pytest.importorskip("pydantic_monty")
from aiohttp_tiny_mcp.monty import CodeMode  # noqa: E402


class Empty(BaseModel):
    pass


class Item(BaseModel):
    number: int


PROGRAM = {
    "code": """
import asyncio, tools
saved = await tools.write()
results = await asyncio.gather(*[tools.question(number=i) for i in range(10)])
try:
    await tools.write()
except ToolError as exc:
    error = str(exc)
[saved, results, error]
"""
}


def server(done, **settings):
    registry = Registry(
        "test", "1", extensions=[CodeMode(max_calls=11, max_processes=1)], **settings
    )

    @registry.tool
    async def write(args: Empty):
        done.append(-1)
        return "saved"

    @registry.tool
    async def question(args: Item, ex: Exchange):
        first = await ex.ask("same", elicit(str(args.number)))
        extra = None
        if args.number == 4:
            extra = (await ex.ask("again", elicit("extra"))).content["value"]
        done.append(args.number)
        return [args.number, first.action, first.content.get("value"), extra]

    return registry


def respond(request):
    message = request["params"]["message"]
    if message == "2":
        return elicit_decline()
    if message == "8":
        return elicit_cancel()
    return elicit_accept({"value": "reply " + message})


def check(result, done):
    assert not result.is_error
    saved, results, error = json.loads(result.content[0].text)
    assert saved == "saved"
    assert "call limit" in error
    assert sorted(done) == list(range(-1, 10))
    for i in range(10):
        action = {2: "decline", 8: "cancel"}.get(i, "accept")
        value = f"reply {i}" if action == "accept" else None
        assert results[i] == [i, action, value, "reply extra" if i == 4 else None]


async def test_ten_questions_on_three_nodes(new_store):
    done = []

    async def node(**kwargs):
        store = new_store()
        try:
            async with over_http(server(done, session_store=store)) as client:
                return await client.call_tool("code_mode", PROGRAM, **kwargs)
        finally:
            await store.storage.close()

    result = await node()
    for count in (10, 1):
        requests = result["inputRequests"]
        assert len(requests) == count
        if count == 10:
            assert done == [-1]
        else:
            assert sorted(done) == [i for i in range(-1, 10) if i != 4]
        replies = {key: respond(request) for key, request in reversed(requests.items())}
        result = await node(request_state=result["requestState"], input_responses=replies)
    check(result, done)


async def test_ten_questions_on_stream():
    done = []
    questions = []

    async def answer(request):
        questions.append(request["params"]["message"])
        return respond(request)

    async with over_http(server(done), adapter="2025-11-25", on_ask=answer) as client:
        check(await client.call_tool("code_mode", PROGRAM), done)
    assert sorted(questions) == [*list("0123456789"), "extra"]


@pytest.mark.timeout(5)
@pytest.mark.parametrize("adapter", ["2026-07-28", "2025-11-25"])
@pytest.mark.parametrize("failure", ["error", "timeout"])
async def test_stop_siblings(adapter, failure):
    registry = Registry("test", "1", extensions=[CodeMode(timeout=0.5, max_processes=1)])
    stopped = asyncio.Event()
    started = asyncio.Event()

    @registry.tool
    async def wait(args: Empty):
        started.set()
        try:
            await asyncio.Event().wait()
        finally:
            stopped.set()

    @registry.tool
    async def other(args: Empty, ex: Exchange):
        await started.wait()
        if failure == "error":
            raise ValueError("failed")
        await ex.ask("same", elicit("Answer?"))

    async def unexpected(request):
        pytest.fail("A sibling still has work.")

    async with over_http(registry, adapter=adapter, on_ask=unexpected) as client:
        code = "import tools, asyncio\nawait asyncio.gather(tools.wait(), tools.other())"
        result = await client.call_tool("code_mode", {"code": code})
        assert result.is_error
        assert ("timed out" in result.content[0].text) == (failure == "timeout")
        assert stopped.is_set()
        assert not (await client.call_tool("code_mode", {"code": "42"})).is_error


@pytest.mark.parametrize("adapter", ["2026-07-28", "2025-11-25"])
async def test_completed_write_and_a_later_error(adapter):
    done = []
    registry = server(done)

    @registry.tool
    async def fail(args: Empty, ex: Exchange):
        await ex.ask("same", elicit("fail"))
        raise ValueError("failed after input")

    async def answer(request):
        assert done == [-1]
        return respond(request)

    code = """
import tools, asyncio
try:
    await asyncio.gather(tools.write(), tools.fail(), tools.question(number=3))
except ToolError:
    result = "error"
result
"""
    async with over_http(registry, adapter=adapter, on_ask=answer) as client:
        result = await client.call_tool("code_mode", {"code": code})
        assert not result.is_error
        assert json.loads(result.content[0].text) == "error"
    assert done.count(-1) == 1


async def test_wait_keeps_each_result_and_error(run_code):
    registry = Registry("test", "1", extensions=[CodeMode()])

    class Sensor(BaseModel):
        sensor: str

    @registry.tool
    async def read(args: Sensor) -> int:
        if args.sensor == "west":
            raise RuntimeError("Unknown sensor.")
        return len(args.sensor)

    # The example of docs/guide/code-mode.md.
    code = """
import asyncio, tools

tasks = [asyncio.create_task(tools.read(sensor=name)) for name in ("north", "south", "west")]
await asyncio.wait(tasks)
{
    "values": [task.result() for task in tasks if task.exception() is None],
    "errors": [str(task.exception()) for task in tasks if task.exception() is not None],
}
"""
    assert await run_code(registry, code) == {
        "values": [5, 5],
        "errors": ["RuntimeError: Unknown sensor."],
    }
