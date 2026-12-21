import asyncio

import pytest
from pydantic import BaseModel

from aiohttp_tiny_mcp import (
    CallToolResult,
    Client,
    Exchange,
    MemorySessionStore,
    NeedInput,
    Principal,
    Registry,
    TaskHandle,
    TaskMaybe,
    TaskStatus,
    TextContent,
    elicit,
    elicit_accept,
)
from aiohttp_tiny_mcp.extensions.tasks import TASKS_EXTENSION, Tasks
from aiohttp_tiny_mcp.storage.namespaces import namespace
from aiohttp_tiny_mcp.testing import connect, over_http, pick, serving

pytest.importorskip("pydantic_monty")
from aiohttp_tiny_mcp.monty import CodeMode  # noqa: E402


class Item(BaseModel):
    name: str = "item"


def reports(registry, started):
    async def report(name):
        started.append(name)
        return Item(name=name)

    @registry.tool
    async def build(args: Item, ex: Exchange) -> TaskHandle[Item]:
        return await ex.create_task(report(args.name))

    @registry.tool
    async def draft(args: Item, ex: Exchange) -> TaskMaybe[Item]:
        if args.name == "now" or not ex.can_create_task:
            return args
        return await ex.create_task(report(args.name))

    @registry.tool
    async def plain(args: Item):
        return {"taskId": args.name, "resultType": "task"}


@pytest.mark.parametrize("native", [False, True])
async def test_job_and_immediate_results(native):
    registry = Registry("test", "1", extensions=[Tasks(tools=not native), CodeMode()])
    started = []
    reports(registry, started)
    code = """
import tools
from tasks import Job
unused = tools.build(name="unused")
job = await tools.build(name="first")
other = await tools.call("draft", name="second")
now = await tools.draft(name="now")
[isinstance(job, Job), isinstance(other, Job), now, await tools.plain(),
 await job.wait(), await job.wait(), await other.wait()]
"""
    extensions = {TASKS_EXTENSION: {}} if native else {}
    async with (
        serving(registry) as url,
        Client(url + "?tools=code", pick("2026-07-28"), extensions=extensions) as client,
    ):
        result = await client.call_tool("code_mode", {"code": code})
        assert isinstance(result, CallToolResult)
        assert result.structured_content == [
            True,
            True,
            {"name": "now"},
            {"taskId": "item", "resultType": "task"},
            {"name": "first"},
            {"name": "first"},
            {"name": "second"},
        ]
    assert started == ["first", "second"]


@pytest.mark.parametrize("helpers", [True, False])
async def test_task_access_requires_a_reader(run_code, helpers):
    mode = CodeMode(tools={"draft", "build"} if helpers else None)
    registry = Registry("test", "1", extensions=[Tasks(tools=helpers), mode])
    reports(registry, [])
    code = """
import tools, sandbox
["build" in sandbox.tools(), "tasks" in sandbox.modules(), await tools.draft()]
"""
    assert await run_code(registry, code) == [False, False, {"name": "item"}]


@pytest.mark.parametrize(
    ("case", "message"),
    [
        ("error", "Bad report"),
        ("failed", "No data"),
        ("cancelled", "was cancelled"),
        ("expired", "Job unavailable."),
        ("owner", "Job unavailable."),
        ("namespace", "Job unavailable."),
        ("large", "Result exceeds"),
    ],
)
async def test_repeated_wait_errors(run_code, case, message):
    now = 0
    store = MemorySessionStore(clock=lambda: now)
    registry = Registry(
        "test", "1", extensions=[Tasks(store=store), CodeMode(max_result_bytes=256)]
    )

    @registry.tool
    async def build(args: Item, ex: Exchange) -> TaskHandle[str]:
        nonlocal now
        if case == "owner":
            ex.principal = Principal(subject="other")
        if case == "namespace":
            namespace.set("other")
        handle = await ex.create_task_handle()
        tasks = registry.tasks
        if case == "error":
            await tasks.set_result(handle.task_id, CallToolResult.failure("Bad report"))
        elif case == "failed":
            await tasks.set_error(handle.task_id, "No data")
        elif case == "cancelled":
            await tasks.set_cancelled(handle.task_id)
        elif case == "expired":
            now += tasks.ttl_seconds + 1
        else:
            await tasks.set_result(handle.task_id, "x" * 257)
        return handle

    code = """
import tools
job = await tools.build()
errors = []
for i in range(2):
    try:
        await job.wait()
    except ToolError as exc:
        errors.append(str(exc))
errors
"""
    first, second = await run_code(registry, code)
    assert first == second and message in first


async def test_task_id_is_not_a_job_reference(run_code):
    registry = Registry("test", "1", extensions=[Tasks(), CodeMode()])
    reports(registry, [])
    other = await registry.tasks.open()
    await registry.tasks.set_result(other.id, "unrelated")
    code = f"""
from tasks import Job
await Job({other.id!r}).wait()
"""
    assert "Job unavailable." in await run_code(registry, code, error=True)


async def test_wait_across_store_reads(run_code):
    store = MemorySessionStore()
    registry = Registry(
        "test", "1", extensions=[Tasks(store=store, max_wait=0.01), CodeMode(max_calls=2)]
    )
    writer = Registry("writer", "1", extensions=[Tasks(store=store)])
    ready = asyncio.Future()

    @registry.tool
    async def start(args: Item, ex: Exchange) -> TaskHandle[str]:
        handle = await ex.create_task_handle()
        ready.set_result(handle.task_id)
        return handle

    async def finish():
        task_id = await ready
        await asyncio.sleep(0.05)
        assert await writer.tasks.set_result(task_id, "done")

    code = "import tools\njob = await tools.start()\nawait job.wait()"
    result, _ = await asyncio.gather(run_code(registry, code), finish())
    assert result == "done"


@pytest.mark.parametrize("transport", [connect, over_http])
@pytest.mark.parametrize("timeout", [False, True])
async def test_exit_leaves_the_task_running(timeout, transport):
    registry = Registry("test", "1", extensions=[Tasks(), CodeMode(timeout=1)])
    ids = []

    @registry.tool
    async def start(args: Item, ex: Exchange) -> TaskHandle[str]:
        handle = await ex.create_task_handle()
        ids.append(handle.task_id)
        return handle

    code = "import tools\njob = await tools.start()\n" + ("await job.wait()" if timeout else "42")
    async with transport(registry) as client:
        reply = await client.call_tool("code_mode", {"code": code})
        assert isinstance(reply, CallToolResult)
        if timeout:
            assert isinstance(reply.content[0], TextContent)
            assert reply.is_error and "Changes may persist" in reply.content[0].text
        else:
            assert reply.structured_content == 42
        assert (await registry.tasks.read(ids[0])).status == TaskStatus.WORKING
        assert await registry.tasks.set_result(ids[0], "late")


async def test_gather_waits_in_argument_order(run_code):
    registry = Registry("test", "1", extensions=[Tasks(), CodeMode(concurrency=2)])
    ids = []

    @registry.tool
    async def start(args: Item, ex: Exchange) -> TaskHandle[str]:
        handle = await ex.create_task_handle()
        ids.append(handle.task_id)
        if len(ids) == 3:
            for index in (2, 1, 0):
                await registry.tasks.set_result(ids[index], str(index))
        return handle

    @registry.tool
    async def plain(args: Item):
        return "value"

    code = """
import asyncio, tools
jobs = [await tools.start() for i in range(3)]
ordered = await asyncio.gather(*(job.wait() for job in jobs), jobs[1].wait(), tools.plain())
list(ordered)
"""
    assert await run_code(registry, code) == ["0", "1", "2", "1", "value"]
    assert len(ids) == 3


async def test_gather_reports_the_failed_job(run_code):
    registry = Registry("test", "1", extensions=[Tasks(), CodeMode()])

    @registry.tool
    async def build(args: Item, ex: Exchange) -> TaskHandle[str]:
        handle = await ex.create_task_handle()
        if args.name == "bad":
            await registry.tasks.set_error(handle.task_id, "No data")
        else:
            await registry.tasks.set_result(handle.task_id, "done")
        return handle

    code = """
import asyncio, tools
good, bad = await asyncio.gather(tools.build(), tools.build(name="bad"))
try:
    await asyncio.gather(good.wait(), bad.wait())
except ToolError as exc:
    message = str(exc)
[message, await good.wait()]
"""
    message, value = await run_code(registry, code)
    assert "No data" in message and value == "done"


async def test_resume_jobs_on_another_node(new_store):
    started = []
    code = """
import asyncio, tools
first = await tools.build(name="first")
second = await tools.build(name="second")
result, answer = await asyncio.gather(first.wait(), tools.ask())
again = await first.wait()
last = await second.wait()
try:
    await tools.plain()
except ToolError as exc:
    message = str(exc)
[result, answer, again, last, message]
"""

    async def node(**kwargs):
        store = new_store()
        registry = Registry(
            "test", "1", session_store=store, extensions=[Tasks(), CodeMode(max_calls=5)]
        )
        reports(registry, started)

        @registry.tool
        async def ask(args: Item, ex: Exchange):
            if not ex.answered("ok"):
                raise NeedInput({"ok": elicit("Continue?")})
            return ex.answers["ok"]["answer"]

        try:
            async with over_http(registry) as client:
                return await client.call_tool("code_mode", {"code": code}, **kwargs)
        finally:
            await store.storage.close()

    question = await node()
    assert isinstance(question, dict)
    (key,) = question["inputRequests"]
    reply = await node(
        request_state=question["requestState"],
        input_responses={key: elicit_accept({"answer": "yes"})},
    )
    assert isinstance(reply, CallToolResult)
    assert reply.structured_content == [
        {"name": "first"},
        "yes",
        {"name": "first"},
        {"name": "second"},
        "The program reached its call limit.",
    ]
    assert started == ["first", "second"]
